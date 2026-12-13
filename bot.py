import asyncio
import audioop
import json
import logging
import math
import os
import pathlib
import random
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Literal, Optional

import aiohttp
import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is not set.")

if not discord.opus.is_loaded():
    discord.opus.load_opus("/opt/homebrew/opt/opus/lib/libopus.dylib")

intents = discord.Intents.default()  # slash commands don't need the message content intent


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

        # Register the slash commands with Discord so they show up with autocomplete.
        try:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} slash commands.")
        except Exception as error:
            print(f"Couldn't sync slash commands: {error}")

    async def close(self):
        weekly_report_loop.cancel()
        session = getattr(self, "http_session", None)
        if session:
            await session.close()
        await super().close()


bot = MyBot(
    command_prefix=commands.when_mentioned,  # commands are slash commands: /play
    intents=intents,
    help_command=None,  # we provide our own /help below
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
    "default_search": "ytsearch",  # lets /play accept plain search text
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
# guild_id -> "off" | "queue" | "song"  (what happens to a song after it plays)
loop_modes = {}
# guild_ids where /skip was just used (so "repeat song" moves on instead of repeating)
skip_flags = set()
# keeps background tasks (like loading a playlist) from being garbage collected
background_tasks = set()


DEFAULT_VOLUME = 100  # percent
MAX_VOLUME = 150
VOLUME_STEP = 10


def get_volume(guild_id):
    return guild_cfg(guild_id).get("volume", DEFAULT_VOLUME)


def change_volume(guild_id, percent):
    """Set the music volume for a server. It applies live and is remembered."""
    percent = max(0, min(MAX_VOLUME, int(percent)))
    guild_cfg(guild_id)["volume"] = percent
    save_data()
    mixer = mixers.get(guild_id)
    if mixer:
        mixer.volume = percent / 100
    return percent


def volume_text(percent):
    filled = round(percent / MAX_VOLUME * 10)
    text = f"Volume: **{percent}%** `{'▮' * filled}{'▯' * (10 - filled)}`"
    if percent > 100:
        text += "\nAbove 100% can distort loud songs."
    return text


class MixerSource(discord.AudioSource):
    """Wraps a song to control its volume and let the focus beep play on top of it."""

    def __init__(self, music, volume=1.0):
        self.music = music
        self.volume = volume  # 1.0 = normal; changes apply immediately
        self.overlay = None

    def add_overlay(self, source):
        old, self.overlay = self.overlay, source
        if old is not None:
            old.cleanup()

    def read(self):
        data = self.music.read()
        if data and self.volume != 1.0:
            data = audioop.mul(data, 2, self.volume)  # the beep is not affected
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


# guild_id -> lock, so several /play commands at once are queued in order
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
        "thumbnail": info.get("thumbnail"),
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


def build_now_playing_embed(track):
    """The "Now playing" card, with the song's thumbnail when YouTube gives us one."""
    title = track["title"].replace("[", "(").replace("]", ")")
    if len(title) > 200:
        title = title[:199].rstrip() + "…"
    title = discord.utils.escape_markdown(title)

    embed = discord.Embed(
        title="Now playing",
        description=f"**[{title}]({track['page_url']})**" if track.get("page_url") else f"**{title}**",
        color=discord.Color.blurple(),
    )
    if track.get("duration"):
        embed.add_field(name="Length", value=fmt_clock(track["duration"]))
    if track.get("requested_by"):
        embed.add_field(name="Requested by", value=track["requested_by"])
    if track.get("thumbnail"):
        embed.set_thumbnail(url=track["thumbnail"])  # use set_image for a big picture instead
    return embed


async def finish_track(guild, text_channel, track, mixer, error):
    """Runs when a song ends, is skipped or stops: clean up, loop it, or play the next."""
    if error:
        print(f"Player error: {error}")
    if mixers.get(guild.id) is mixer:
        mixers.pop(guild.id, None)
    if now_playing.get(guild.id) is track:
        now_playing.pop(guild.id, None)

    skipped = guild.id in skip_flags
    skip_flags.discard(guild.id)
    mode = loop_modes.get(guild.id, "off")

    if mode != "off" and guild.voice_client is not None and os.path.exists(track["path"]):
        # Looping: keep the downloaded file and put the song back in the queue.
        queue = queues.setdefault(guild.id, [])
        if mode == "song" and not skipped:
            queue.insert(0, track)  # repeat it right away
        else:
            queue.append(track)     # it goes to the back of the line
    else:
        await delete_file(track["path"])

    queue = queues.get(guild.id) or []
    # Don't post a new "Now playing" card when the very same song is simply repeating.
    announce = not queue or queue[0] is not track
    await play_next(guild, text_channel, announce=announce)


async def play_next(guild, text_channel, announce=True):
    """Play the next song in the queue. Returns the track that started, or None."""
    vc = guild.voice_client
    queue = queues.get(guild.id)

    if vc is None or not vc.is_connected() or not queue:
        return None
    if vc.is_playing() or vc.is_paused():
        return None  # the song stays in the queue until the current one ends

    track = queue.pop(0)
    path = track["path"]

    if not os.path.exists(path):
        print(f"Audio file missing for {track['title']}: {path}")
        await text_channel.send(f"Couldn't play **{track['title']}**, skipping it.")
        return await play_next(guild, text_channel, announce)

    source = discord.FFmpegPCMAudio(path, **FFMPEG_OPTIONS)
    mixer = MixerSource(source, volume=get_volume(guild.id) / 100)
    mixers[guild.id] = mixer
    now_playing[guild.id] = track

    def after_playing(error):
        # This runs on the audio thread, so hand the real work to the event loop.
        asyncio.run_coroutine_threadsafe(
            finish_track(guild, text_channel, track, mixer, error), bot.loop
        )

    vc.play(mixer, after=after_playing)
    if announce:
        await text_channel.send(embed=build_now_playing_embed(track))
    return track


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


def build_queue_embed(queue, current, loop_mode="off"):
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
        parts.append("**Up next**\n*Nothing queued. Add songs with `/play`.*")

    embed = discord.Embed(
        title="Music queue",
        description="\n\n".join(parts),
        color=discord.Color.blurple(),
    )
    if current and current.get("thumbnail"):
        embed.set_thumbnail(url=current["thumbnail"])
    footer = []
    if queue:
        total = sum(t.get("duration") or 0 for t in queue)
        text = f"{len(queue)} song{'s' if len(queue) != 1 else ''} in the queue"
        if total:
            text += f" · {fmt_clock(total)} total"
        footer.append(text)
    if loop_mode != "off":
        footer.append(f"Loop: {loop_mode}")
    if footer:
        embed.set_footer(text=" · ".join(footer))
    return embed


# ---------------------------------------------------------------------------
# Recent songs, playlists and queueing helpers (saved locally)
# ---------------------------------------------------------------------------

# Everyone's recent songs and playlists are saved on this computer, in this file.
MUSIC_FILE = pathlib.Path(__file__).with_name("music_data.json")
HISTORY_LIMIT = 25        # recent songs remembered per person
MAX_PLAYLISTS = 10        # playlists per person
MAX_PLAYLIST_SONGS = 30   # songs per playlist (all are downloaded when it plays)


def load_music_data():
    try:
        data = json.loads(MUSIC_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("unexpected file contents")
    except FileNotFoundError:
        data = {}
    except ValueError:
        backup = MUSIC_FILE.with_suffix(".bak")
        try:
            os.replace(MUSIC_FILE, backup)
            print(f"{MUSIC_FILE.name} was unreadable; moved it to {backup.name}.")
        except OSError:
            pass
        data = {}
    data.setdefault("history", {})    # user_id -> [song, ...] newest first
    data.setdefault("playlists", {})  # user_id -> {name: [song, ...]}
    return data


def save_music_data():
    tmp = MUSIC_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(music_data), encoding="utf-8")
    os.replace(tmp, MUSIC_FILE)


music_data = load_music_data()


def song_entry(track):
    """The part of a track worth saving (not the temporary audio file)."""
    return {
        "title": track["title"],
        "page_url": track["page_url"],
        "duration": track.get("duration"),
        "thumbnail": track.get("thumbnail"),
    }


def recent_songs(user_id):
    return music_data["history"].get(str(user_id), [])


def record_history(user_id, track):
    if not track.get("page_url"):
        return
    songs = music_data["history"].setdefault(str(user_id), [])
    songs[:] = [song for song in songs if song["page_url"] != track["page_url"]]
    songs.insert(0, song_entry(track))
    del songs[HISTORY_LIMIT:]
    save_music_data()


def clean_name(name):
    return " ".join(str(name or "").split()).lower()[:32]


def user_playlists(user_id):
    return music_data["playlists"].setdefault(str(user_id), {})


def find_song(songs, text):
    """Find a song by its link, its number in the list, or part of its title."""
    text = (text or "").strip()
    if not text:
        return None
    for song in songs:
        if song["page_url"] == text:
            return song
    if text.isdigit() and 1 <= int(text) <= len(songs):
        return songs[int(text) - 1]
    needle = text.lower()
    for song in songs:
        if needle in song["title"].lower():
            return song
    return None


def add_songs_to_playlist(user_id, key, songs):
    """Returns (number added, problem message or None)."""
    playlists = user_playlists(user_id)
    if key not in playlists:
        if len(playlists) >= MAX_PLAYLISTS:
            return 0, f"You can have up to {MAX_PLAYLISTS} playlists. Delete one with `/playlist delete` first."
        playlists[key] = []

    existing = playlists[key]
    urls = {song["page_url"] for song in existing}
    added, problem = 0, None
    for song in songs:
        if song["page_url"] in urls:
            continue
        if len(existing) >= MAX_PLAYLIST_SONGS:
            problem = f"A playlist can hold up to {MAX_PLAYLIST_SONGS} songs."
            break
        existing.append(dict(song))
        urls.add(song["page_url"])
        added += 1
    save_music_data()
    return added, problem


def song_lines(songs, limit=25):
    lines = []
    for index, song in enumerate(songs[:limit], start=1):
        title = song["title"].replace("[", "(").replace("]", ")")
        if len(title) > 55:
            title = title[:54].rstrip() + "…"
        line = f"`{index}.` [{discord.utils.escape_markdown(title)}]({song['page_url']})"
        if song.get("duration"):
            line += f" `{fmt_clock(song['duration'])}`"
        lines.append(line)
    if len(songs) > limit:
        lines.append(f"*...and {len(songs) - limit} more*")
    return "\n".join(lines)


def song_choices(songs, current):
    """Autocomplete choices for a list of saved songs. The value is the song's link."""
    needle = (current or "").lower().strip()
    choices = []
    for index, song in enumerate(songs, start=1):
        label = f"{index}. {song['title']}"[:100]
        if needle and needle not in label.lower():
            continue
        value = song["page_url"] if len(song["page_url"]) <= 100 else str(index)
        choices.append(app_commands.Choice(name=label, value=value))
    return choices[:25]


def spawn(coro):
    """Run a coroutine in the background without waiting for it."""
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


async def queue_song(ctx, query, record=True, quiet=False):
    """Download a song and add it to the queue.

    Returns the track, or None (after telling the user why, unless quiet).
    """
    async def tell(message):
        if not quiet:
            await ctx.send(message)

    # The lock keeps songs in the order the commands were sent, even if several
    # arrive together and one finishes downloading before another.
    async with fetch_lock(ctx.guild.id):
        try:
            track = await asyncio.to_thread(fetch_track, query)
        except TrackRejected as error:
            await tell(str(error))
            return None
        except Exception as error:
            print(f"Could not fetch {query!r}: {error}")
            await tell("I couldn't find or load that. Try a different link or search.")
            return None

        if ctx.voice_client is None:
            # Someone used /stop while this song was downloading.
            await delete_file(track["path"])
            await tell("I left the voice channel, so I dropped that song.")
            return None

        track["requested_by"] = ctx.author.display_name
        queues.setdefault(ctx.guild.id, []).append(track)

    if record:
        record_history(ctx.author.id, track)
    return track


async def play_request(ctx, query):
    """Join the voice channel, queue a song, and start playing if nothing is."""
    vc = await ensure_voice(ctx)
    if vc is None:
        return

    track = await queue_song(ctx, query)
    if track is None:
        return

    vc = ctx.voice_client
    if vc.is_playing() or vc.is_paused():
        await ctx.send(f"Added to queue: **{track['title']}**")
        return

    started = await play_next(ctx.guild, ctx.channel, announce=False)
    if started:
        await ctx.send(embed=build_now_playing_embed(started))
    else:
        await ctx.send("I couldn't start that song. Please try again.")


async def load_playlist(ctx, songs, name):
    """Download a playlist's songs one by one, playing as soon as the first is ready."""
    loaded = 0
    stopped = False
    try:
        for song in songs:
            if ctx.voice_client is None:
                stopped = True  # someone used /stop
                break
            track = await queue_song(ctx, song["page_url"], record=False, quiet=True)
            if track is None:
                continue
            loaded += 1
            vc = ctx.voice_client
            if vc and not vc.is_playing() and not vc.is_paused():
                await play_next(ctx.guild, ctx.channel)
    except Exception as error:
        print(f"Loading playlist {name!r} failed: {error}")

    if stopped:
        return
    if loaded == 0:
        await ctx.send(f"I couldn't load any songs from **{name}**.")
    elif loaded < len(songs):
        await ctx.send(f"Loaded {loaded} of {len(songs)} songs from **{name}**. The rest couldn't be loaded.")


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

MIN_RECORD_SECONDS = 60       # a timer stopped sooner than this isn't saved to the stats
MAX_PAUSE_SECONDS = 60 * 60   # a timer paused for longer than this is ended

# user_id -> session dict (see new_focus_session)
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


class SessionContext:
    """What a running focus timer needs from the command that started it.

    A slash command's own reply expires after 15 minutes, but timers last up to
    two hours, so the timer talks through the channel instead.
    """

    def __init__(self, ctx):
        self.author = ctx.author
        self.guild = ctx.guild
        self.channel = ctx.channel

    @property
    def voice_client(self):
        return self.guild.voice_client if self.guild else None

    async def send(self, *args, **kwargs):
        return await self.channel.send(*args, **kwargs)


def new_focus_session(minutes, started):
    return {
        "task": None,
        "minutes": minutes,
        "started": started,
        "remaining": minutes * 60.0,   # seconds left as of segment_start
        "segment_start": started,      # when the current running stretch began
        "paused": False,
        "paused_at": None,
        "paused_total": 0.0,
        "wake": asyncio.Event(),       # tells the timer task that pause/resume happened
    }


def focus_remaining(session):
    if session["paused"]:
        return session["remaining"]
    return max(0.0, session["remaining"] - (time.time() - session["segment_start"]))


def pause_focus(session):
    session["remaining"] = focus_remaining(session)
    session["paused"] = True
    session["paused_at"] = time.time()
    session["wake"].set()


def resume_focus(session):
    now = time.time()
    session["paused_total"] += now - session["paused_at"]
    session["paused"] = False
    session["paused_at"] = None
    session["segment_start"] = now
    session["wake"].set()


def save_partial_session(ctx, session):
    """Count the time that was focused in a timer that ended early."""
    focused = session["minutes"] * 60 - focus_remaining(session)
    if focused >= MIN_RECORD_SECONDS:
        record_session(ctx, session["started"], focused, completed=False)


async def run_focus(ctx, session):
    minutes, started = session["minutes"], session["started"]
    expired = False
    try:
        while True:
            if session["paused"]:
                try:
                    await asyncio.wait_for(session["wake"].wait(), timeout=MAX_PAUSE_SECONDS)
                except asyncio.TimeoutError:
                    expired = True
                    break
                session["wake"].clear()
                continue

            remaining = focus_remaining(session)
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(session["wake"].wait(), timeout=remaining)
            except asyncio.TimeoutError:
                break  # the time is up
            session["wake"].clear()  # woken by pause or resume: look at the state again
    except asyncio.CancelledError:
        # Stopped or replaced early: still count the time that was focused.
        save_partial_session(ctx, session)
        raise
    finally:
        # Only remove our own entry (not a newer session that replaced us).
        if focus_sessions.get(ctx.author.id) is session:
            focus_sessions.pop(ctx.author.id, None)

    if expired:
        save_partial_session(ctx, session)
        try:
            await ctx.send(
                f"{ctx.author.mention} Your focus timer was paused for too long, so I ended it. "
                "The time you focused still counts."
            )
        except discord.HTTPException as error:
            print(f"Couldn't send the focus expiry message: {error}")
        return

    ended = time.time()
    record_session(ctx, started, minutes * 60, completed=True)

    description = (
        f"**{fmt_duration(minutes * 60)}** focused, "
        f"from <t:{int(started)}:t> to <t:{int(ended)}:t>."
    )
    if session["paused_total"] >= 60:
        description += f" Paused for {fmt_duration(session['paused_total'])}."

    embed = build_stats_embed(
        ctx.author.id,
        "Focus session complete",
        discord.Color.green(),
        description=description,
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
        print("Note: GROQ_API_KEY is not set, so /chat is disabled.")


# ---------------------------------------------------------------------------
# AI chat commands
# ---------------------------------------------------------------------------

@bot.hybrid_command(name="chat", description="Chat with the AI")
@app_commands.describe(message="What you want to say")
@commands.cooldown(1, 5, commands.BucketType.user)
async def chat(ctx, *, message: str):
    if len(message) > MAX_INPUT_CHARS:
        await ctx.send(f"That's a bit long. Keep it under {MAX_INPUT_CHARS} characters.")
        return

    await ctx.defer()  # the AI can take longer than Discord's 3 second reply limit
    key = (ctx.channel.id, ctx.author.id)

    try:
        reply = await ask_ai(key, message)
    except ChatError as error:
        await ctx.send(str(error))
        return

    # Never let the AI ping @everyone or roles.
    no_pings = discord.AllowedMentions.none()
    for chunk in split_message(reply):
        await ctx.send(chunk, allowed_mentions=no_pings)


@bot.hybrid_command(name="chatreset", description="Make the AI forget your conversation")
async def chat_reset(ctx):
    chat_history.pop((ctx.channel.id, ctx.author.id), None)
    await ctx.send("Okay, I've forgotten our conversation.")


# ---------------------------------------------------------------------------
# Music commands
# ---------------------------------------------------------------------------

@bot.hybrid_command(name="play", description="Play or queue a song from a link or search")
@app_commands.describe(query="A link, or words to search for")
@commands.guild_only()
async def play(ctx, *, query: str):
    await ctx.defer()  # looking up a song can take longer than the 3 second reply limit
    await play_request(ctx, query)


@bot.hybrid_command(name="skip", description="Skip the current song, or remove a song from the queue")
@app_commands.describe(song="Leave empty to skip the current song, or pick a song in the queue")
@commands.guild_only()
async def skip(ctx, song: Optional[int] = None):
    if song is not None and song < 0:
        await ctx.send("Pick a song from the queue, or leave this empty to skip the current song.")
        return

    if song:  # a position in the queue
        queue = queues.get(ctx.guild.id, [])
        if not 1 <= song <= len(queue):
            await ctx.send(f"There's no song #{song} in the queue. Use `/queue` to see it.")
            return
        track = queue.pop(song - 1)
        await delete_file(track["path"])
        await ctx.send(f"Removed **{track['title']}** (#{song}) from the queue.")
        return

    vc = ctx.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        skip_flags.add(ctx.guild.id)  # so "repeat song" moves on instead of repeating
        vc.stop()  # triggers the next song automatically
        await ctx.send("Skipped.")
    else:
        await ctx.send("Nothing is playing.")


@skip.autocomplete("song")
async def skip_autocomplete(interaction: discord.Interaction, current: str):
    queue = queues.get(interaction.guild_id, [])
    playing = now_playing.get(interaction.guild_id)

    choices = []
    if playing:
        choices.append(app_commands.Choice(name=f"Current song: {playing['title']}"[:100], value=0))
    for index, track in enumerate(queue, start=1):
        choices.append(app_commands.Choice(name=f"{index}. {track['title']}"[:100], value=index))

    needle = (current or "").lower().strip()
    if needle:
        choices = [choice for choice in choices if needle in choice.name.lower()]
    return choices[:25]


@bot.hybrid_command(name="pause", description="Pause the music")
@commands.guild_only()
async def pause(ctx):
    vc = ctx.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.send("Paused.")
    else:
        await ctx.send("Nothing is playing.")


@bot.hybrid_command(name="resume", description="Resume the music")
@commands.guild_only()
async def resume(ctx):
    vc = ctx.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("Resumed.")
    else:
        await ctx.send("Nothing is paused.")


@bot.hybrid_command(name="queue", description="Show what's playing and what's up next")
@commands.guild_only()
async def show_queue(ctx):
    queue = queues.get(ctx.guild.id, [])
    current = now_playing.get(ctx.guild.id)

    if not queue and not current:
        await ctx.send("The queue is empty.")
        return

    await ctx.send(embed=build_queue_embed(queue, current, loop_modes.get(ctx.guild.id, "off")))


@bot.hybrid_command(name="stop", description="Stop the music, clear the queue and leave")
@commands.guild_only()
async def stop(ctx):
    loop_modes.pop(ctx.guild.id, None)  # turn looping off so nothing is kept for another round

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


@bot.hybrid_command(name="volume", description="Show or set the music volume")
@app_commands.describe(level=f"Volume in percent (0-{MAX_VOLUME}). Leave empty to see the current volume")
@commands.guild_only()
async def volume(ctx, level: Optional[app_commands.Range[int, 0, MAX_VOLUME]] = None):
    if level is None:
        await ctx.send(volume_text(get_volume(ctx.guild.id)))
        return
    await ctx.send(volume_text(change_volume(ctx.guild.id, level)))


@bot.hybrid_command(name="volumeup", description="Turn the music volume up")
@app_commands.describe(step=f"How many percent to add (default {VOLUME_STEP})")
@commands.guild_only()
async def volume_up(ctx, step: app_commands.Range[int, 1, 100] = VOLUME_STEP):
    current = get_volume(ctx.guild.id)
    if current >= MAX_VOLUME:
        await ctx.send(f"Already at the maximum ({MAX_VOLUME}%).")
        return
    await ctx.send(volume_text(change_volume(ctx.guild.id, current + step)))


@bot.hybrid_command(name="volumedown", description="Turn the music volume down")
@app_commands.describe(step=f"How many percent to remove (default {VOLUME_STEP})")
@commands.guild_only()
async def volume_down(ctx, step: app_commands.Range[int, 1, 100] = VOLUME_STEP):
    current = get_volume(ctx.guild.id)
    if current <= 0:
        await ctx.send("The volume is already at 0%.")
        return
    await ctx.send(volume_text(change_volume(ctx.guild.id, current - step)))


@bot.hybrid_command(name="loop", description="Loop the queue, repeat the current song, or turn looping off")
@app_commands.describe(mode="queue: songs go to the back after they play. song: repeat the current song. Leave empty to toggle")
@commands.guild_only()
async def loop_command(ctx, mode: Optional[Literal["off", "queue", "song"]] = None):
    current = loop_modes.get(ctx.guild.id, "off")
    if mode is None:
        mode = "off" if current != "off" else "queue"

    if mode == "off":
        loop_modes.pop(ctx.guild.id, None)
        await ctx.send("Looping is off.")
    elif mode == "queue":
        loop_modes[ctx.guild.id] = "queue"
        await ctx.send("Looping the queue. Songs go to the back of the queue after they play.")
    else:
        loop_modes[ctx.guild.id] = "song"
        await ctx.send("Repeating the current song. Use `/skip` to move on, or `/loop off` to stop.")


@bot.hybrid_command(name="recent", description="Show the songs you played recently")
async def recent(ctx):
    songs = recent_songs(ctx.author.id)
    if not songs:
        await ctx.send("You haven't played anything yet. Use `/play` to get started.", ephemeral=True)
        return

    embed = discord.Embed(
        title="Your recent songs",
        description=song_lines(songs),
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Use /replay to play one again, or /playlist save to keep them in a playlist")
    await ctx.send(embed=embed, ephemeral=True)


@bot.hybrid_command(name="replay", description="Play one of your recent songs again")
@app_commands.describe(song="Start typing to pick from your recent songs")
@commands.guild_only()
async def replay(ctx, song: str):
    found = find_song(recent_songs(ctx.author.id), song)
    if not found:
        await ctx.send("I couldn't find that in your recent songs. Use `/recent` to see them.")
        return

    await ctx.defer()
    await play_request(ctx, found["page_url"])


@replay.autocomplete("song")
async def replay_autocomplete(interaction: discord.Interaction, current: str):
    return song_choices(recent_songs(interaction.user.id), current)


@bot.hybrid_group(name="playlist", description="Make and play playlists from your recent songs")
async def playlist(ctx):
    if ctx.invoked_subcommand is None:
        await ctx.send("Use `/playlist save`, `add`, `remove`, `show`, `list`, `play` or `delete`.")


async def playlist_name_autocomplete(interaction: discord.Interaction, current: str):
    needle = clean_name(current)
    names = [name for name in user_playlists(interaction.user.id) if needle in name]
    return [app_commands.Choice(name=name, value=name) for name in names[:25]]


@playlist.command(name="save", description="Save your recent songs into a playlist (creates it, or adds to it)")
@app_commands.describe(name="What to call the playlist", count="How many of your most recent songs to save")
async def playlist_save(ctx, name: str, count: app_commands.Range[int, 1, HISTORY_LIMIT] = 10):
    key = clean_name(name)
    if not key:
        await ctx.send("Give the playlist a name.")
        return

    recent_list = recent_songs(ctx.author.id)[:count]
    if not recent_list:
        await ctx.send("You haven't played anything yet, so there's nothing to save. Use `/play` first.")
        return

    # Saved in the order you played them (oldest first).
    added, problem = add_songs_to_playlist(ctx.author.id, key, list(reversed(recent_list)))
    total = len(user_playlists(ctx.author.id).get(key, []))
    if problem and not added and key not in user_playlists(ctx.author.id):
        await ctx.send(problem)
        return

    message = f"Saved {added} song{'s' if added != 1 else ''} to **{key}** ({total} in total)."
    if added == 0 and not problem:
        message = f"Those songs are already in **{key}**."
    if problem:
        message += f" {problem}"
    await ctx.send(message + " Play it with `/playlist play`.")


@playlist_save.autocomplete("name")
async def playlist_save_name_autocomplete(interaction: discord.Interaction, current: str):
    return await playlist_name_autocomplete(interaction, current)


@playlist.command(name="add", description="Add one of your recent songs to a playlist")
@app_commands.describe(name="The playlist", song="Start typing to pick from your recent songs")
async def playlist_add(ctx, name: str, song: str):
    key = clean_name(name)
    if not key:
        await ctx.send("Give the playlist a name.")
        return

    found = find_song(recent_songs(ctx.author.id), song)
    if not found:
        await ctx.send("I couldn't find that in your recent songs. Use `/recent` to see them.")
        return

    added, problem = add_songs_to_playlist(ctx.author.id, key, [found])
    if problem:
        await ctx.send(problem)
    elif not added:
        await ctx.send(f"**{found['title']}** is already in **{key}**.")
    else:
        await ctx.send(f"Added **{found['title']}** to **{key}**.")


@playlist_add.autocomplete("name")
async def playlist_add_name_autocomplete(interaction: discord.Interaction, current: str):
    return await playlist_name_autocomplete(interaction, current)


@playlist_add.autocomplete("song")
async def playlist_add_song_autocomplete(interaction: discord.Interaction, current: str):
    return song_choices(recent_songs(interaction.user.id), current)


@playlist.command(name="remove", description="Remove a song from a playlist")
@app_commands.describe(name="The playlist", song="Start typing to pick a song in it")
async def playlist_remove(ctx, name: str, song: str):
    key = clean_name(name)
    songs = user_playlists(ctx.author.id).get(key)
    if songs is None:
        await ctx.send("You don't have a playlist with that name. Use `/playlist list` to see yours.")
        return

    found = find_song(songs, song)
    if not found:
        await ctx.send(f"I couldn't find that in **{key}**. Use `/playlist show` to see it.")
        return

    songs.remove(found)
    save_music_data()
    await ctx.send(f"Removed **{found['title']}** from **{key}**.")


@playlist_remove.autocomplete("name")
async def playlist_remove_name_autocomplete(interaction: discord.Interaction, current: str):
    return await playlist_name_autocomplete(interaction, current)


@playlist_remove.autocomplete("song")
async def playlist_remove_song_autocomplete(interaction: discord.Interaction, current: str):
    key = clean_name(getattr(interaction.namespace, "name", None))
    return song_choices(user_playlists(interaction.user.id).get(key, []), current)


@playlist.command(name="show", description="Show the songs in a playlist")
@app_commands.describe(name="The playlist")
async def playlist_show(ctx, name: str):
    key = clean_name(name)
    songs = user_playlists(ctx.author.id).get(key)
    if songs is None:
        await ctx.send("You don't have a playlist with that name. Use `/playlist list` to see yours.", ephemeral=True)
        return
    if not songs:
        await ctx.send(f"**{key}** is empty. Add songs with `/playlist add` or `/playlist save`.", ephemeral=True)
        return

    embed = discord.Embed(title=f"Playlist: {key}", description=song_lines(songs), color=discord.Color.blurple())
    embed.set_footer(text=f"{len(songs)} song{'s' if len(songs) != 1 else ''}")
    await ctx.send(embed=embed, ephemeral=True)


@playlist_show.autocomplete("name")
async def playlist_show_name_autocomplete(interaction: discord.Interaction, current: str):
    return await playlist_name_autocomplete(interaction, current)


@playlist.command(name="list", description="List your playlists")
async def playlist_list(ctx):
    playlists = user_playlists(ctx.author.id)
    if not playlists:
        await ctx.send("You don't have any playlists yet. Play some songs, then use `/playlist save`.", ephemeral=True)
        return

    lines = [f"**{name}**: {len(songs)} song{'s' if len(songs) != 1 else ''}" for name, songs in playlists.items()]
    await ctx.send("**Your playlists**\n" + "\n".join(lines), ephemeral=True)


@playlist.command(name="delete", description="Delete a playlist")
@app_commands.describe(name="The playlist to delete")
async def playlist_delete(ctx, name: str):
    key = clean_name(name)
    playlists = user_playlists(ctx.author.id)
    if key not in playlists:
        await ctx.send("You don't have a playlist with that name. Use `/playlist list` to see yours.")
        return

    del playlists[key]
    save_music_data()
    await ctx.send(f"Deleted the playlist **{key}**.")


@playlist_delete.autocomplete("name")
async def playlist_delete_name_autocomplete(interaction: discord.Interaction, current: str):
    return await playlist_name_autocomplete(interaction, current)


@playlist.command(name="play", description="Queue every song in a playlist")
@app_commands.describe(
    name="The playlist",
    shuffle="Play the songs in random order",
    loop="Keep looping the queue so the playlist repeats",
)
@commands.guild_only()
async def playlist_play(ctx, name: str, shuffle: bool = False, loop: bool = False):
    key = clean_name(name)
    songs = user_playlists(ctx.author.id).get(key)
    if songs is None:
        await ctx.send("You don't have a playlist with that name. Use `/playlist list` to see yours.")
        return
    if not songs:
        await ctx.send(f"**{key}** is empty. Add songs with `/playlist add` or `/playlist save`.")
        return

    await ctx.defer()
    vc = await ensure_voice(ctx)
    if vc is None:
        return

    songs = list(songs)
    if shuffle:
        random.shuffle(songs)
    if loop:
        loop_modes[ctx.guild.id] = "queue"

    extras = (" shuffled" if shuffle else "") + (" and looping" if loop and shuffle else " looping" if loop else "")
    await ctx.send(
        f"Loading **{key}** ({len(songs)} song{'s' if len(songs) != 1 else ''}{',' if extras else ''}{extras}). "
        "The first song starts as soon as it's ready."
    )
    spawn(load_playlist(SessionContext(ctx), songs, key))


@playlist_play.autocomplete("name")
async def playlist_play_name_autocomplete(interaction: discord.Interaction, current: str):
    return await playlist_name_autocomplete(interaction, current)


# ---------------------------------------------------------------------------
# Focus timer commands
# ---------------------------------------------------------------------------

@bot.hybrid_command(name="focus", description="Start a focus timer")
@app_commands.describe(minutes=f"How long to focus ({MIN_FOCUS_MINUTES}-{MAX_FOCUS_MINUTES} minutes)")
async def focus(ctx, minutes: app_commands.Range[int, MIN_FOCUS_MINUTES, MAX_FOCUS_MINUTES] = 25):
    if not MIN_FOCUS_MINUTES <= minutes <= MAX_FOCUS_MINUTES:
        await ctx.send(
            f"Pick a time between {MIN_FOCUS_MINUTES} and {MAX_FOCUS_MINUTES} minutes. "
            "Example: `/focus 45`"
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
    session = new_focus_session(minutes, started)
    session["task"] = asyncio.create_task(run_focus(SessionContext(ctx), session))
    focus_sessions[ctx.author.id] = session

    ends_at = int(started + minutes * 60)
    await ctx.send(
        f"Focus session started for **{minutes} minutes**. "
        f"I'll ping you <t:{ends_at}:R>. Good luck!"
    )


@bot.hybrid_command(name="focuspause", description="Pause your focus timer")
async def focus_pause(ctx):
    session = focus_sessions.get(ctx.author.id)
    if not session:
        await ctx.send("You don't have an active focus session. Try `/focus 25`.")
        return
    if session["paused"]:
        await ctx.send("Your timer is already paused. Use `/focusresume` to continue.")
        return

    pause_focus(session)
    left = max(1, math.ceil(focus_remaining(session) / 60))
    await ctx.send(
        f"Timer paused with about **{left} minute(s)** left. Use `/focusresume` to continue "
        f"(I'll end it after {MAX_PAUSE_SECONDS // 60} minutes of pause)."
    )


@bot.hybrid_command(name="focusresume", description="Resume your paused focus timer")
async def focus_resume(ctx):
    session = focus_sessions.get(ctx.author.id)
    if not session:
        await ctx.send("You don't have an active focus session. Try `/focus 25`.")
        return
    if not session["paused"]:
        await ctx.send("Your timer isn't paused.")
        return

    resume_focus(session)
    ends_at = int(time.time() + focus_remaining(session))
    await ctx.send(f"Timer resumed. I'll ping you <t:{ends_at}:R>.")


@bot.hybrid_command(name="focusleft", description="See how much time is left on your focus timer")
async def focus_left(ctx):
    session = focus_sessions.get(ctx.author.id)
    if not session:
        await ctx.send("You don't have an active focus session. Try `/focus 25`.")
        return

    left = max(1, math.ceil(focus_remaining(session) / 60))
    state = " (paused)" if session["paused"] else ""
    await ctx.send(f"About **{left} minute(s)** left in your focus session{state}.")


@bot.hybrid_command(name="focusstop", description="Cancel your focus timer")
async def focus_stop(ctx):
    session = focus_sessions.pop(ctx.author.id, None)
    if not session:
        await ctx.send("You don't have an active focus session.")
        return

    session["task"].cancel()
    await ctx.send("Focus session cancelled. The time you focused still counts.")


@bot.hybrid_command(name="focusstats", description="See your focus stats")
async def focus_stats(ctx):
    embed = build_stats_embed(
        ctx.author.id,
        f"Focus stats for {ctx.author.display_name}",
        discord.Color.blurple(),
    )
    await ctx.send(embed=embed)


@bot.hybrid_command(name="weeklychannel", description="Post the weekly focus report in this channel")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def weekly_channel(ctx):
    guild_cfg(ctx.guild.id)["report_channel"] = ctx.channel.id
    save_data()
    await ctx.send("Weekly focus reports will be posted in this channel.")


@bot.hybrid_command(name="weeklyreport", description="Post this week's focus report now")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def weekly_report(ctx):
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

@bot.hybrid_command(name="help", description="Show what the bot can do")
async def commands_help(ctx):
    await ctx.send(
        "**AI chat**\n"
        "`/chat` - Chat with the AI\n"
        "`/chatreset` - Make the AI forget your conversation\n\n"
        "**Music** (join a voice channel first)\n"
        "`/play` - Play or queue a song from a link or search\n"
        "`/pause` / `/resume` - Pause or resume\n"
        "`/skip` - Skip the current song, or pick a song in the queue to remove it\n"
        "`/queue` - Show what's playing and up next\n"
        "`/volume`, `/volumeup`, `/volumedown` - Change the volume\n"
        "`/loop` - Loop the queue, repeat the current song, or turn looping off\n"
        "`/stop` - Stop, clear the queue, and leave\n\n"
        "**Recent songs and playlists**\n"
        "`/recent` - See the songs you played recently\n"
        "`/replay` - Play one of your recent songs again\n"
        "`/playlist save` - Save your recent songs into a playlist\n"
        "`/playlist add` / `remove` - Add or remove a song\n"
        "`/playlist show` / `list` / `delete` - Look at or delete playlists\n"
        "`/playlist play` - Queue a whole playlist (optionally shuffled or looping)\n\n"
        "**Focus timer**\n"
        f"`/focus` - Start a timer ({MIN_FOCUS_MINUTES}-{MAX_FOCUS_MINUTES} minutes). "
        "Join a voice channel to hear a beep when it ends\n"
        "`/focuspause` / `/focusresume` - Pause or resume your timer\n"
        "`/focusleft` - See time remaining\n"
        "`/focusstop` - Cancel your timer\n"
        "`/focusstats` - See your focus stats\n"
        "`/weeklychannel` - (Manage Server) Post weekly reports in this channel\n"
        "`/weeklyreport` - (Manage Server) Post this week's report now"
    )


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.CommandOnCooldown):
        message = f"Slow down! Try again in {error.retry_after:.0f}s."
    elif isinstance(error, commands.MissingPermissions):
        message = "You need the Manage Server permission to use that."
    elif isinstance(error, commands.NoPrivateMessage):
        message = "That command only works in a server."
    elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
        message = "That doesn't look right. Try `/help` to see how the command works."
    else:
        print(f"Error in command {ctx.command}: {error!r}")
        message = "Something went wrong running that command."

    try:
        await ctx.send(message)
    except discord.HTTPException:
        pass


bot.run(TOKEN, log_level=logging.INFO)