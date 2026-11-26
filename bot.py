import asyncio
import audioop
import json
import logging
import os
import pathlib
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from datetime import time as dtime

import aiohttp
import discord
import yt_dlp
from discord.ext import commands, tasks
from dotenv import load_dotenv


load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is not set.")


intents = discord.Intents.default()
intents.message_content = True


class MyBot(commands.Bot):
    async def setup_hook(self):
        # One shared HTTP session for all AI chat requests.
        self.http_session = aiohttp.ClientSession()
        # Remove downloaded audio left over from a previous run.
        for leftover in DOWNLOAD_DIR.glob("*"):
            try:
                leftover.unlink()
            except OSError:
                pass
        weekly_report_loop.start()

    async def close(self):
        weekly_report_loop.cancel()
        session = getattr(self, "http_session", None)
        if session:
            await session.close()
        await super().close()


bot = MyBot(
    command_prefix="!",
    intents=intents,
    help_command=None,  # we provide our own !help below
)


# ---------------------------------------------------------------------------
# AI chat settings and state (Groq free tier)
# ---------------------------------------------------------------------------

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

SYSTEM_PROMPT = (
    "You are a friendly, concise assistant inside a Discord server. "
    "Keep answers short (a few sentences unless asked for more) and use plain "
    "text with light formatting. You are an AI, not a therapist or doctor. "
    "If someone seems to be in distress, respond kindly, encourage them to "
    "talk to someone they trust, and if they may be in danger or mention "
    "harming themselves, urge them to contact local emergency services or a "
    "crisis helpline right away."
)

MAX_HISTORY_MESSAGES = 10   # last 5 exchanges are remembered per user per channel
MAX_INPUT_CHARS = 1000

# (channel_id, user_id) -> list of {"role": ..., "content": ...}
chat_history = {}


class ChatError(Exception):
    """An error with a message that is safe to show to Discord users."""


async def ask_ai(key, user_text):
    if not GROQ_API_KEY:
        raise ChatError("AI chat isn't set up yet (missing GROQ_API_KEY).")

    history = chat_history.setdefault(key, [])
    messages = (
        [{"role": "system", "content": SYSTEM_PROMPT}]
        + history
        + [{"role": "user", "content": user_text}]
    )
    payload = {
        "model": GROQ_MODEL,
        "messages": messages,
        # Reasoning models "think" first, so leave room for that plus the answer.
        "max_completion_tokens": 1500,
        "temperature": 0.7,
    }
    if "gpt-oss" in GROQ_MODEL:
        payload["reasoning_effort"] = "low"  # faster, shorter thinking for chat
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "User-Agent": "discord-bot/1.0",
    }

    try:
        async with bot.http_session.post(
            GROQ_URL,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status in (401, 403):
                raise ChatError("The AI key was rejected. Check GROQ_API_KEY.")
            if resp.status == 429:
                raise ChatError("I'm being rate limited right now. Try again in a minute.")
            if resp.status in (400, 404):
                print(f"Groq error {resp.status}: {await resp.text()}")
                raise ChatError(
                    "The AI request was rejected. The model may have been retired: "
                    "check GROQ_MODEL (see the terminal for details)."
                )
            if resp.status != 200:
                print(f"Groq error {resp.status}: {await resp.text()}")
                raise ChatError("The AI service had a problem. Try again later.")
            data = await resp.json()
    except asyncio.TimeoutError:
        raise ChatError("The AI took too long to answer. Try again.")
    except aiohttp.ClientError as error:
        print(f"Groq connection error: {error}")
        raise ChatError("I couldn't reach the AI service.")

    try:
        reply = data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, AttributeError):
        raise ChatError("The AI sent back something I couldn't read.")

    if not reply:
        raise ChatError("The AI gave an empty answer. Try rephrasing.")

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})
    del history[:-MAX_HISTORY_MESSAGES]

    return reply


def split_message(text, limit=1900):
    """Split text into chunks that fit Discord's 2000 character limit."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


# ---------------------------------------------------------------------------
# Music settings and state
# ---------------------------------------------------------------------------

# Songs are downloaded by yt-dlp to a temp folder, played, then deleted.
DOWNLOAD_DIR = pathlib.Path(tempfile.gettempdir()) / "discord_bot_audio"
DOWNLOAD_DIR.mkdir(exist_ok=True)

MAX_DURATION_SECONDS = 2 * 60 * 60  # refuse anything longer than 2 hours

YTDL_OPTIONS = {
    # Discord only carries roughly 64-128 kbps audio, so a smaller stream sounds the
    # same but downloads faster. Falls back to the best audio if none is that small.
    "format": "bestaudio[abr<=80]/bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "default_search": "ytsearch",  # lets !play accept plain search text
    "retries": 3,
    "socket_timeout": 15,
}

FFMPEG_OPTIONS = {"options": "-vn"}

# guild_id -> list of {"title", "page_url", "duration", "requested_by"}
queues = {}
# guild_id -> the track that is playing right now
now_playing = {}
# guild_id -> MixerSource wrapping the current song (lets us overlay a beep)
mixers = {}


class MixerSource(discord.AudioSource):
    """Wraps a song and lets a short sound (the focus beep) play on top of it."""

    def __init__(self, music):
        self.music = music
        self.overlay = None

    def add_overlay(self, source):
        old, self.overlay = self.overlay, source
        if old is not None:
            old.cleanup()

    def read(self):
        data = self.music.read()
        overlay = self.overlay
        if overlay is not None:
            extra = overlay.read()
            if extra:
                if data:
                    data = audioop.add(data, extra, 2)
            else:
                self.overlay = None
                overlay.cleanup()
        return data

    def is_opus(self):
        return False

    def cleanup(self):
        self.music.cleanup()
        overlay, self.overlay = self.overlay, None
        if overlay is not None:
            overlay.cleanup()


class TrackRejected(Exception):
    """A song we won't play. The message is safe to show to users."""


# guild_id -> lock, so several !play commands at once are queued in order
fetch_locks = {}


def fetch_lock(guild_id):
    return fetch_locks.setdefault(guild_id, asyncio.Lock())


def fetch_track(query):
    """Look up a song, download its audio once, and return its details.

    Runs in a thread because it is slow.
    """
    started = time.time()
    file_id = uuid.uuid4().hex
    reasons = []

    def reject(info, *, incomplete=False):
        if info.get("is_live"):
            reasons.append("Live streams aren't supported. Try a regular video.")
            return "live stream"
        duration = info.get("duration")
        if duration and duration > MAX_DURATION_SECONDS:
            hours = MAX_DURATION_SECONDS // 3600
            reasons.append(f"That one is too long (the limit is {hours} hours).")
            return "too long"
        return None

    options = dict(YTDL_OPTIONS)
    options["outtmpl"] = str(DOWNLOAD_DIR / f"{file_id}.%(ext)s")
    options["match_filter"] = reject

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(query, download=True)

        if reasons:
            raise TrackRejected(reasons[0])

        if info and "entries" in info:
            entries = [entry for entry in info["entries"] if entry]
            info = entries[0] if entries else None
        if info is None:
            raise TrackRejected("I couldn't find that. Try a different link or search.")

        files = [p for p in DOWNLOAD_DIR.glob(f"{file_id}.*") if p.suffix != ".part"]
        if not files:
            raise RuntimeError("The download finished but no audio file was found.")
        path = max(files, key=lambda p: p.stat().st_size)
    except BaseException:
        # Don't leave half-downloaded files behind.
        for leftover in DOWNLOAD_DIR.glob(f"{file_id}.*"):
            try:
                leftover.unlink()
            except OSError:
                pass
        raise

    title = info.get("title") or "Unknown title"
    print(f"Fetched {title!r} in {time.time() - started:.1f}s")
    return {
        "title": title,
        "page_url": info.get("webpage_url") or query,
        "duration": info.get("duration"),
        "path": str(path),
    }


async def delete_file(path):
    """Delete a file, retrying briefly because Windows may still hold it."""
    for _ in range(10):
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            await asyncio.sleep(1)
        except OSError:
            return


async def ensure_voice(ctx):
    """Join the author's voice channel (or move to it). Returns the client."""
    if ctx.author.voice is None:
        await ctx.send("Join a voice channel first.")
        return None

    channel = ctx.author.voice.channel
    vc = ctx.voice_client

    if vc is None:
        vc = await channel.connect()
    elif vc.channel != channel:
        await vc.move_to(channel)

    return vc


async def play_next(guild, text_channel):
    """Play the next song in the queue, if there is one."""
    vc = guild.voice_client
    queue = queues.get(guild.id)

    if vc is None or not vc.is_connected() or not queue:
        return
    if vc.is_playing() or vc.is_paused():
        return  # the song stays in the queue until the current one ends

    track = queue.pop(0)
    path = track["path"]

    if not os.path.exists(path):
        print(f"Audio file missing for {track['title']}: {path}")
        await text_channel.send(f"Couldn't play **{track['title']}**, skipping it.")
        await play_next(guild, text_channel)
        return

    mixer = MixerSource(discord.FFmpegPCMAudio(path, **FFMPEG_OPTIONS))
    mixers[guild.id] = mixer
    now_playing[guild.id] = track

    def after_playing(error):
        if error:
            print(f"Player error: {error}")
        if mixers.get(guild.id) is mixer:
            mixers.pop(guild.id, None)
        if now_playing.get(guild.id) is track:
            now_playing.pop(guild.id, None)
        asyncio.run_coroutine_threadsafe(delete_file(path), bot.loop)
        asyncio.run_coroutine_threadsafe(play_next(guild, text_channel), bot.loop)

    vc.play(mixer, after=after_playing)
    await text_channel.send(f"Now playing: **{track['title']}**")


# ---- queue display helpers ------------------------------------------------

def fmt_clock(seconds):
    """3:33 or 1:02:03."""
    seconds = int(seconds or 0)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_track(track, max_title=55):
    title = track["title"].replace("[", "(").replace("]", ")")
    if len(title) > max_title:
        title = title[: max_title - 1].rstrip() + "…"
    title = discord.utils.escape_markdown(title)

    line = f"[{title}]({track['page_url']})" if track.get("page_url") else title
    if track.get("duration"):
        line += f" `{fmt_clock(track['duration'])}`"
    if track.get("requested_by"):
        line += f" · {discord.utils.escape_markdown(track['requested_by'])}"
    return line


def build_queue_embed(queue, current):
    parts = []
    if current:
        parts.append("**Now playing**\n" + format_track(current))

    if queue:
        lines = [f"`{i}.` {format_track(t)}" for i, t in enumerate(queue[:10], start=1)]
        extra = len(queue) - 10
        if extra > 0:
            lines.append(f"*...and {extra} more*")
        parts.append("**Up next**\n" + "\n".join(lines))
    else:
        parts.append("**Up next**\n*Nothing queued. Add songs with `!play`.*")

    embed = discord.Embed(
        title="Music queue",
        description="\n\n".join(parts),
        color=discord.Color.blurple(),
    )
    if queue:
        total = sum(t.get("duration") or 0 for t in queue)
        footer = f"{len(queue)} song{'s' if len(queue) != 1 else ''} in the queue"
        if total:
            footer += f" · {fmt_clock(total)} total"
        embed.set_footer(text=footer)
    return embed


# ---------------------------------------------------------------------------
# Focus timer settings, stats storage and reports
# ---------------------------------------------------------------------------

MIN_FOCUS_MINUTES = 20
MAX_FOCUS_MINUTES = 120

BEEP_SECONDS = 5
BEEP_SOURCE = f"sine=frequency=440:duration={BEEP_SECONDS}"

# Weekly report: posted on this weekday (0 = Monday ... 6 = Sunday) at this hour,
# using this computer's local time. It covers the 7 days before midnight of that
# day, so Monday keeps it aligned with Monday-Sunday weeks.
WEEKLY_REPORT_WEEKDAY = 0
WEEKLY_REPORT_HOUR = 9

# Sessions are saved here so stats and weekly reports survive restarts.
DATA_FILE = pathlib.Path(__file__).with_name("focus_data.json")

# user_id -> {"task": asyncio.Task, "ends_at": datetime}
focus_sessions = {}


def load_data():
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("unexpected file contents")
    except FileNotFoundError:
        data = {}
    except ValueError:
        # Keep the unreadable file instead of overwriting it.
        backup = DATA_FILE.with_suffix(".bak")
        try:
            os.replace(DATA_FILE, backup)
            print(f"{DATA_FILE.name} was unreadable; moved it to {backup.name}.")
        except OSError:
            pass
        data = {}
    data.setdefault("sessions", [])
    data.setdefault("guilds", {})
    return data


def save_data():
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(focus_data), encoding="utf-8")
    os.replace(tmp, DATA_FILE)


focus_data = load_data()


def guild_cfg(guild_id):
    return focus_data["guilds"].setdefault(str(guild_id), {})


def record_session(ctx, started, seconds, completed):
    focus_data["sessions"].append({
        "user": ctx.author.id,
        "guild": ctx.guild.id if ctx.guild else 0,
        "start": int(started),
        "seconds": int(seconds),
        "completed": completed,
    })
    save_data()


def fmt_duration(seconds):
    if seconds <= 0:
        return "0m"
    if seconds < 60:
        return "<1m"
    minutes = round(seconds / 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


def totals(user_id, since_ts):
    seconds = count = 0
    for s in focus_data["sessions"]:
        if s["user"] == user_id and s["start"] >= since_ts:
            seconds += s["seconds"]
            count += 1
    return seconds, count


def streak_days(user_id):
    """Consecutive days (ending today, or yesterday) with at least one session."""
    days = {
        datetime.fromtimestamp(s["start"]).date()
        for s in focus_data["sessions"]
        if s["user"] == user_id
    }
    day = datetime.now().date()
    if day not in days:
        day -= timedelta(days=1)
    streak = 0
    while day in days:
        streak += 1
        day -= timedelta(days=1)
    return streak


def build_stats_embed(user_id, title, color, description=None):
    now = datetime.now()
    today_start = datetime.combine(now.date(), dtime.min).timestamp()
    week_start = datetime.combine(
        now.date() - timedelta(days=now.weekday()), dtime.min
    ).timestamp()

    embed = discord.Embed(title=title, description=description, color=color)
    for name, since in (("Today", today_start), ("This week", week_start), ("All time", 0)):
        seconds, count = totals(user_id, since)
        embed.add_field(
            name=name,
            value=f"{fmt_duration(seconds)}\n{count} session{'s' if count != 1 else ''}",
        )
    streak = streak_days(user_id)
    embed.add_field(name="Streak", value=f"{streak} day{'s' if streak != 1 else ''}")
    return embed


def build_report_embed(guild_id, start_ts, end_ts, title):
    rows = [
        s for s in focus_data["sessions"]
        if s["guild"] == guild_id and start_ts <= s["start"] < end_ts
    ]
    if not rows:
        return None

    per_user = {}
    for s in rows:
        per_user[s["user"]] = per_user.get(s["user"], 0) + s["seconds"]

    ranking = sorted(per_user.items(), key=lambda item: item[1], reverse=True)[:5]
    labels = ["🥇", "🥈", "🥉", "4.", "5."]
    lines = [
        f"{labels[i]} <@{user_id}> · {fmt_duration(seconds)}"
        for i, (user_id, seconds) in enumerate(ranking)
    ]

    embed = discord.Embed(
        title=title,
        description=f"<t:{int(start_ts)}:D> to <t:{int(end_ts) - 1}:D>",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Total focused", value=fmt_duration(sum(per_user.values())))
    embed.add_field(name="Sessions", value=str(len(rows)))
    embed.add_field(name="People", value=str(len(per_user)))
    embed.add_field(name="Top focusers", value="\n".join(lines), inline=False)
    return embed


def latest_report_time(now):
    """The most recent moment (<= now) at which the weekly report was due."""
    days_back = (now.weekday() - WEEKLY_REPORT_WEEKDAY) % 7
    due = datetime.combine(
        (now - timedelta(days=days_back)).date(), dtime(hour=WEEKLY_REPORT_HOUR)
    )
    if due > now:
        due -= timedelta(days=7)
    return due


def report_channel_for(guild_id):
    cfg = focus_data["guilds"].get(str(guild_id), {})
    channel_id = cfg.get("report_channel") or cfg.get("last_channel")
    return bot.get_channel(channel_id) if channel_id else None


async def send_weekly_reports(start_ts, end_ts):
    guild_ids = {
        s["guild"] for s in focus_data["sessions"]
        if s["guild"] and start_ts <= s["start"] < end_ts
    }
    for guild_id in guild_ids:
        embed = build_report_embed(guild_id, start_ts, end_ts, "Weekly focus report")
        channel = report_channel_for(guild_id)
        if embed is None or channel is None:
            continue
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as error:
            print(f"Couldn't post the weekly report in guild {guild_id}: {error}")


@tasks.loop(minutes=10)
async def weekly_report_loop():
    try:
        due = latest_report_time(datetime.now())
        due_key = due.isoformat()
        last = focus_data.get("last_report")

        if last is None:
            # First run: don't post an old report, just remember where we are.
            focus_data["last_report"] = due_key
            save_data()
            return
        if last == due_key:
            return

        end = datetime.combine(due.date(), dtime.min)
        start = end - timedelta(days=7)
        await send_weekly_reports(start.timestamp(), end.timestamp())

        focus_data["last_report"] = due_key
        save_data()
    except Exception as error:
        print(f"Weekly report check failed: {error}")


@weekly_report_loop.before_loop
async def before_weekly_report_loop():
    await bot.wait_until_ready()


# ---- focus beep -------------------------------------------------------------

def make_beep():
    return discord.FFmpegPCMAudio(
        BEEP_SOURCE,
        before_options="-f lavfi",
        options="-vn",
    )


async def leave_if_idle(guild):
    vc = guild.voice_client
    if vc and not vc.is_playing() and not vc.is_paused() and not queues.get(guild.id):
        await vc.disconnect()


async def play_beep(ctx):
    """Play the focus beep: over the music, in the current channel, or by joining."""
    guild = ctx.guild
    if guild is None:
        return

    vc = guild.voice_client
    mixer = mixers.get(guild.id)

    if vc and vc.is_connected():
        if mixer and vc.is_playing():
            mixer.add_overlay(make_beep())  # beep on top of the music
        elif vc.is_playing() or vc.is_paused():
            return  # music is paused, so nothing would be heard anyway
        else:
            vc.play(make_beep())
        return

    voice = ctx.author.voice
    if voice is None or voice.channel is None:
        return  # not in a voice channel, so the text message has to do

    vc = await voice.channel.connect()
    vc.play(
        make_beep(),
        after=lambda error: asyncio.run_coroutine_threadsafe(
            leave_if_idle(guild), bot.loop
        ),
    )


async def run_focus(ctx, minutes, started):
    try:
        await asyncio.sleep(minutes * 60)
    except asyncio.CancelledError:
        # Stopped or replaced early: still count the time that was focused.
        elapsed = time.time() - started
        if elapsed >= 60:
            record_session(ctx, started, elapsed, completed=False)
        raise
    finally:
        # Only remove our own entry (not a newer session that replaced us).
        session = focus_sessions.get(ctx.author.id)
        if session and session["task"] is asyncio.current_task():
            focus_sessions.pop(ctx.author.id, None)

    ended = time.time()
    record_session(ctx, started, minutes * 60, completed=True)

    embed = build_stats_embed(
        ctx.author.id,
        "Focus session complete",
        discord.Color.green(),
        description=(
            f"**{fmt_duration(minutes * 60)}** focused, "
            f"from <t:{int(started)}:t> to <t:{int(ended)}:t>."
        ),
    )
    try:
        await ctx.send(
            f"{ctx.author.mention} Your {minutes}-minute focus session is done. "
            "Great work! Take a short break.",
            embed=embed,
        )
    except discord.HTTPException as error:
        print(f"Couldn't send the focus summary: {error}")

    try:
        await play_beep(ctx)
    except Exception as error:
        print(f"Couldn't play the focus beep: {error}")


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    if not GROQ_API_KEY:
        print("Note: GROQ_API_KEY is not set, so !chat is disabled.")


# ---------------------------------------------------------------------------
# AI chat commands
# ---------------------------------------------------------------------------

@bot.command()
@commands.cooldown(1, 5, commands.BucketType.user)
async def chat(ctx, *, message: str):
    """Chat with the AI."""
    if len(message) > MAX_INPUT_CHARS:
        await ctx.send(f"That's a bit long. Keep it under {MAX_INPUT_CHARS} characters.")
        return

    key = (ctx.channel.id, ctx.author.id)

    async with ctx.typing():
        try:
            reply = await ask_ai(key, message)
        except ChatError as error:
            await ctx.send(str(error))
            return

    # Never let the AI ping @everyone or roles.
    no_pings = discord.AllowedMentions.none()
    for chunk in split_message(reply):
        await ctx.send(chunk, allowed_mentions=no_pings)


@bot.command(name="chatreset")
async def chat_reset(ctx):
    """Forget the current conversation."""
    chat_history.pop((ctx.channel.id, ctx.author.id), None)
    await ctx.send("Okay, I've forgotten our conversation.")


# ---------------------------------------------------------------------------
# Music commands
# ---------------------------------------------------------------------------

@bot.command()
@commands.guild_only()
async def play(ctx, *, query: str):
    """Play a link or search text from YouTube and other supported sites."""
    vc = await ensure_voice(ctx)
    if vc is None:
        return

    # The lock keeps songs in the order the commands were sent, even if several
    # arrive together and one finishes downloading before another.
    async with fetch_lock(ctx.guild.id):
        async with ctx.typing():
            try:
                track = await asyncio.to_thread(fetch_track, query)
            except TrackRejected as error:
                await ctx.send(str(error))
                return
            except Exception as error:
                print(f"Could not fetch {query!r}: {error}")
                await ctx.send("I couldn't find or load that. Try a different link or search.")
                return

        if ctx.voice_client is None:
            # Someone used !stop while this song was downloading.
            await delete_file(track["path"])
            await ctx.send("I left the voice channel, so I dropped that song.")
            return

        track["requested_by"] = ctx.author.display_name
        queues.setdefault(ctx.guild.id, []).append(track)

    vc = ctx.voice_client
    if vc.is_playing() or vc.is_paused():
        await ctx.send(f"Added to queue: **{track['title']}**")
    else:
        await play_next(ctx.guild, ctx.channel)


@bot.command()
@commands.guild_only()
async def skip(ctx):
    vc = ctx.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()  # triggers the next song automatically
        await ctx.send("Skipped.")
    else:
        await ctx.send("Nothing is playing.")


@bot.command()
@commands.guild_only()
async def pause(ctx):
    vc = ctx.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.send("Paused.")
    else:
        await ctx.send("Nothing is playing.")


@bot.command()
@commands.guild_only()
async def resume(ctx):
    vc = ctx.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("Resumed.")
    else:
        await ctx.send("Nothing is paused.")


@bot.command(name="queue")
@commands.guild_only()
async def show_queue(ctx):
    queue = queues.get(ctx.guild.id, [])
    current = now_playing.get(ctx.guild.id)

    if not queue and not current:
        await ctx.send("The queue is empty.")
        return

    await ctx.send(embed=build_queue_embed(queue, current))


@bot.command()
@commands.guild_only()
async def stop(ctx):
    """Stop the music, clear the queue, and leave the voice channel."""
    # Clear first so nothing auto-plays next, and delete songs that never played.
    for track in queues.pop(ctx.guild.id, []):
        await delete_file(track["path"])

    vc = ctx.voice_client
    if vc:
        vc.stop()
        await vc.disconnect()
        await ctx.send("Stopped and left the voice channel.")
    else:
        await ctx.send("I'm not in a voice channel.")


# ---------------------------------------------------------------------------
# Focus timer commands
# ---------------------------------------------------------------------------

@bot.command()
async def focus(ctx, minutes: int = 25):
    """Start a focus timer (20-120 minutes)."""
    if not MIN_FOCUS_MINUTES <= minutes <= MAX_FOCUS_MINUTES:
        await ctx.send(
            f"Pick a time between {MIN_FOCUS_MINUTES} and {MAX_FOCUS_MINUTES} minutes. "
            "Example: `!focus 45`"
        )
        return

    existing = focus_sessions.get(ctx.author.id)
    if existing:
        existing["task"].cancel()

    if ctx.guild:
        # Remember where focus is used, as the fallback channel for weekly reports.
        guild_cfg(ctx.guild.id)["last_channel"] = ctx.channel.id
        save_data()

    started = time.time()
    ends_at = datetime.now() + timedelta(minutes=minutes)
    task = asyncio.create_task(run_focus(ctx, minutes, started))
    focus_sessions[ctx.author.id] = {"task": task, "ends_at": ends_at}

    await ctx.send(
        f"Focus session started for **{minutes} minutes**. "
        f"I'll ping you <t:{int(ends_at.timestamp())}:R>. Good luck!"
    )


@bot.command(name="focusleft")
async def focus_left(ctx):
    session = focus_sessions.get(ctx.author.id)
    if not session:
        await ctx.send("You don't have an active focus session. Try `!focus 25`.")
        return

    remaining = session["ends_at"] - datetime.now()
    minutes_left = max(1, int(remaining.total_seconds() // 60))
    await ctx.send(f"About **{minutes_left} minute(s)** left in your focus session.")


@bot.command(name="focusstop")
async def focus_stop(ctx):
    session = focus_sessions.pop(ctx.author.id, None)
    if not session:
        await ctx.send("You don't have an active focus session.")
        return

    session["task"].cancel()
    await ctx.send("Focus session cancelled. The time you focused still counts.")


@bot.command(name="focusstats")
async def focus_stats(ctx):
    """Show your own focus stats."""
    embed = build_stats_embed(
        ctx.author.id,
        f"Focus stats for {ctx.author.display_name}",
        discord.Color.blurple(),
    )
    await ctx.send(embed=embed)


@bot.command(name="weeklychannel")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def weekly_channel(ctx):
    """Post the weekly focus report in this channel."""
    guild_cfg(ctx.guild.id)["report_channel"] = ctx.channel.id
    save_data()
    await ctx.send("Weekly focus reports will be posted in this channel.")


@bot.command(name="weeklyreport")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def weekly_report(ctx):
    """Post this week's report so far (Monday until now)."""
    now = datetime.now()
    week_start = datetime.combine(now.date() - timedelta(days=now.weekday()), dtime.min)
    embed = build_report_embed(
        ctx.guild.id,
        week_start.timestamp(),
        now.timestamp() + 1,
        "Focus report: this week so far",
    )
    if embed is None:
        await ctx.send("Nobody has focused yet this week.")
        return
    await ctx.send(embed=embed)


# ---------------------------------------------------------------------------
# Help and error handling
# ---------------------------------------------------------------------------

@bot.command(name="help")
async def commands_help(ctx):
    await ctx.send(
        "**AI chat**\n"
        "`!chat <message>` - Chat with the AI\n"
        "`!chatreset` - Make the AI forget your conversation\n\n"
        "**Music** (join a voice channel first)\n"
        "`!play <link or search>` - Play or queue a song\n"
        "`!pause` / `!resume` - Pause or resume\n"
        "`!skip` - Skip the current song\n"
        "`!queue` - Show what's playing and up next\n"
        "`!stop` - Stop, clear the queue, and leave\n\n"
        "**Focus timer**\n"
        f"`!focus <{MIN_FOCUS_MINUTES}-{MAX_FOCUS_MINUTES}>` - Start a timer in minutes (default 25). "
        "Join a voice channel to hear a beep when it ends\n"
        "`!focusleft` - See time remaining\n"
        "`!focusstop` - Cancel your timer\n"
        "`!focusstats` - See your focus stats\n"
        "`!weeklychannel` - (Manage Server) Post weekly reports in this channel\n"
        "`!weeklyreport` - (Manage Server) Post this week's report now"
    )


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(
            "You're missing something. Try `!help` to see how the command works."
        )
    elif isinstance(error, commands.BadArgument):
        await ctx.send(
            "That doesn't look right. Try `!help` to see how the command works."
        )
    elif isinstance(error, commands.CommandOnCooldown):
        await ctx.send(f"Slow down! Try again in {error.retry_after:.0f}s.")
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("You need the Manage Server permission to use that.")
    elif isinstance(error, commands.NoPrivateMessage):
        await ctx.send("That command only works in a server.")
    elif isinstance(error, commands.CommandNotFound):
        return
    else:
        print(f"Error in command {ctx.command}: {error}")


bot.run(TOKEN, log_level=logging.INFO)