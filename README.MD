# Discord Focus & Music Bot

A Discord bot built with [discord.py](https://github.com/Rapptz/discord.py) that combines:

- **Music** from YouTube and other sites: a queue, volume, looping, skipping any song in the queue, and a "Now playing" card with the song's thumbnail
- **Recent songs and playlists** that you build from what you've played
- **A focus timer** (20 to 120 minutes) with pause and resume, a beep when it ends, personal stats and a weekly server report
- **AI chat** powered by a free [Groq](https://groq.com) model

Everything is a slash command, so Discord autocompletes them as soon as you type `/`.

## Commands

### Music

| Command | What it does |
| --- | --- |
| `/play <link or search>` | Play a song, or add it to the queue |
| `/pause` / `/resume` | Pause or resume the music |
| `/skip [song]` | Skip the current song. Pick a song from the list to remove it from the queue instead |
| `/queue` | Show what's playing and what's up next |
| `/loop [mode]` | `queue`: songs go to the back after they play. `song`: repeat the current song. `off`. With no mode it toggles queue looping |
| `/volume [level]` | Show the volume, or set it (0 to 150%) |
| `/volumeup [step]` / `/volumedown [step]` | Change the volume (10% by default) |
| `/stop` | Stop the music, clear the queue, turn looping off and leave the voice channel |

### Recent songs and playlists

| Command | What it does |
| --- | --- |
| `/recent` | Show the songs you played recently (only you see it) |
| `/replay <song>` | Play one of your recent songs again (pick it from the autocomplete list) |
| `/playlist save <name> [count]` | Save your last `count` recent songs into a playlist (creates it, or adds to it) |
| `/playlist add <name> <song>` | Add one of your recent songs to a playlist |
| `/playlist remove <name> <song>` | Remove a song from a playlist |
| `/playlist show <name>` / `list` / `delete <name>` | Look at your playlists, or delete one |
| `/playlist play <name> [shuffle] [loop]` | Queue the whole playlist, optionally shuffled and looping |

### Focus timer

| Command | What it does |
| --- | --- |
| `/focus [minutes]` | Start a focus timer (20 to 120 minutes, default 25) |
| `/focuspause` / `/focusresume` | Pause or resume your timer |
| `/focusleft` | See how much time is left |
| `/focusstop` | Cancel your timer (the time you focused still counts) |
| `/focusstats` | See your focus time today, this week and all time, plus your streak |
| `/weeklychannel` | Post the weekly focus report in this channel (needs Manage Server) |
| `/weeklyreport` | Post this week's report so far (needs Manage Server) |

### AI chat and help

| Command | What it does |
| --- | --- |
| `/chat <message>` | Chat with the AI |
| `/chatreset` | Make the AI forget your conversation |
| `/help` | List all commands |

## Requirements

- **Python 3.10 or newer** (developed and tested on 3.12; newer versions work too)
- **[FFmpeg](https://ffmpeg.org/download.html)** on your PATH, for playing audio
- **[Deno](https://deno.com)**, which yt-dlp uses to read YouTube
- **Opus** (a system audio library). Windows needs nothing extra, and on Linux it's usually one package. See the macOS note below.
- A **Discord bot token** (see below)
- *Optional:* a free **[Groq API key](https://console.groq.com/keys)** for `/chat`

| System | Install FFmpeg, Deno and Opus |
| --- | --- |
| macOS | `brew install ffmpeg deno opus` |
| Windows | `winget install ffmpeg` and `winget install DenoLand.Deno` |
| Linux (Debian/Ubuntu) | `sudo apt install ffmpeg libopus0`, then install Deno from [deno.com](https://deno.com) |

After installing anything, **fully close and reopen your terminal or editor** so it picks up the new PATH. Check with `ffmpeg -version` and `deno --version`.

### Opus path (important)

Near the top of `bot.py` there are two lines that load Opus from a Homebrew path on macOS (Apple Silicon):

```python
if not discord.opus.is_loaded():
    discord.opus.load_opus("/opt/homebrew/opt/opus/lib/libopus.dylib")
```

- **macOS with Apple Silicon:** keep them (after `brew install opus`). On an Intel Mac the path is usually `/usr/local/opt/opus/lib/libopus.dylib`.
- **Windows and most Linux setups:** discord.py finds Opus by itself. **Delete those two lines**, or the bot will crash on start-up when the path doesn't exist.

## Setup

### 1. Create the Discord bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Go to the **Bot** tab, click **Reset Token**, and copy the token. You'll need it in step 3.
   The bot uses slash commands, so you do **not** need to enable any Privileged Gateway Intents.
3. Go to **OAuth2 → URL Generator**. Under **Scopes** tick `bot` and `applications.commands`.
4. Under **Bot Permissions** tick:
   - View Channels
   - Send Messages
   - **Embed Links** (the Now playing card, queue and stats are embeds)
   - Connect
   - Speak
5. Open the generated URL, choose your server and click **Authorize**.

### 2. Install the bot

```bash
git clone https://github.com/<your-username>/<your-repo>.git
cd <your-repo>

python -m venv venv
# Windows:
venv\Scripts\activate
# macOS / Linux:
source venv/bin/activate

pip install -r requirements.txt
```

### 3. Add your keys

Copy `.env.example` to `.env` and fill it in:

```
DISCORD_TOKEN=your_discord_bot_token_here
GROQ_API_KEY=your_groq_api_key_here
```

- `GROQ_API_KEY` is optional. Without it everything works except `/chat`.
- `GROQ_MODEL` is also optional (default `openai/gpt-oss-120b`). Groq retires models from time to time. If `/chat` says the request was rejected, pick a current model from the [Groq models page](https://console.groq.com/docs/models) and set `GROQ_MODEL` in `.env`.

**Never commit `.env` or share your token.** If it leaks, reset it in the Developer Portal right away.

### 4. Run it

```bash
python bot.py
```

You should see `Logged in as ...` and `Synced 24 slash commands.` Slash commands can take a minute to appear in Discord. Press `Ctrl+R` to refresh Discord if they don't show up right away.

Then join a voice channel and try `/play lofi hip hop`.

## How it works

### Music

- Each song is looked up and downloaded **once**, when you use `/play`, by [yt-dlp](https://github.com/yt-dlp/yt-dlp). It plays from that file and the file is deleted afterwards, so songs further down the queue start instantly.
- The first song waits for the lookup, usually a few seconds. The terminal prints `Fetched '...' in 4.2s` so you can see the timing.
- Plain words search YouTube, and links from other sites that yt-dlp supports also work.
- Live streams and videos longer than 2 hours are refused.
- The "Now playing" card shows the song's thumbnail, length and who requested it.
- The volume changes live while a song plays and is remembered per server.
- **Skipping a song in the queue:** use `/skip` and pick a song from the list, or type its number from `/queue`. The current song isn't affected.
- **Looping:** `queue` mode keeps each song's downloaded file and puts the song at the back of the queue after it plays. `song` mode repeats the current song, and `/skip` still moves on. Looping is turned off by `/stop`.

### Recent songs and playlists

- Every song you `/play` is added to your own list of **recent songs** (the last 25, newest first, with repeats merged).
- `/playlist save` turns your most recent songs into a playlist, in the order you played them. Use `add` and `remove` to fine-tune it, and `/playlist play` to queue it (add `loop` to keep it repeating).
- Playlists store links, not audio. Every time you play one, its songs are downloaded again, one after another, and the first song starts as soon as it's ready. Songs that have since been removed are skipped and reported.
- Limits: 25 recent songs, 10 playlists per person, 30 songs per playlist.
- This is all saved on your own computer in `music_data.json`.

### Focus timer

- `/focus` starts a timer. When it ends the bot pings you with a summary card: session length, today / this week / all-time totals and your day streak.
- **Beep:** if you're in a voice channel when the timer ends, you hear a 5 second beep. If music is playing, the beep plays on top of it. If the music is paused, or you're not in a voice channel, you only get the message.
- **Pause:** `/focuspause` freezes the countdown and `/focusresume` continues it. A timer paused for more than an hour is ended automatically.
- **Stats:** cancelled timers still count the time you actually focused (if it was at least a minute).
- **Weekly report:** every **Monday at 9:00** (this computer's local time) the bot posts the previous Monday to Sunday: total focused time, number of sessions and people, and a top 5 leaderboard. It goes to the channel set with `/weeklychannel`, or otherwise the last channel where someone used `/focus`. If the bot was off at that time, it posts the missed report the next time it starts. Use `/weeklyreport` to see the week so far at any time.
- Focus data is saved in `focus_data.json`, so stats survive restarts. A running timer does **not** survive a restart.

### AI chat

`/chat` sends your message to Groq and replies in the channel. The bot remembers your last 5 exchanges per channel until you use `/chatreset`. There is a 5 second cooldown per user, and the AI can't ping `@everyone`.

## Settings

These are plain constants near the top of each section in `bot.py`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `MIN_FOCUS_MINUTES` / `MAX_FOCUS_MINUTES` | 20 / 120 | Allowed timer lengths |
| `BEEP_SECONDS` | 5 | Length of the beep |
| `MAX_PAUSE_SECONDS` | 3600 | How long a timer can stay paused |
| `MIN_RECORD_SECONDS` | 60 | Cancelled timers shorter than this aren't saved |
| `WEEKLY_REPORT_WEEKDAY` / `WEEKLY_REPORT_HOUR` | 0 (Monday) / 9 | When the weekly report is posted |
| `MAX_DURATION_SECONDS` | 7200 | Longest song allowed |
| `DEFAULT_VOLUME` / `MAX_VOLUME` / `VOLUME_STEP` | 100 / 150 / 10 | Volume settings (percent) |
| `HISTORY_LIMIT` | 25 | Recent songs remembered per person |
| `MAX_PLAYLISTS` / `MAX_PLAYLIST_SONGS` | 10 / 30 | Playlist limits |
| `MAX_HISTORY_MESSAGES` | 10 | AI chat memory (5 exchanges) |
| `YTDL_OPTIONS["format"]` | `bestaudio[abr<=80]/...` | Audio quality to download. Discord carries about 64 to 128 kbps, so this is smaller and faster with no audible difference. Use `bestaudio/best` for the highest quality. |

## Project files

| File | Purpose |
| --- | --- |
| `bot.py` | The whole bot |
| `requirements.txt` | Python packages |
| `.env.example` | Template for your `.env` file (copy it and add your keys) |
| `.gitignore` | Keeps secrets and your data files out of git |
| `focus_data.json` | *Created while running.* Focus sessions and per-server settings (volume, report channel) |
| `music_data.json` | *Created while running.* Everyone's recent songs and playlists |

## Privacy and data

- `focus_data.json` and `music_data.json` store Discord **user and server IDs**, focus session times, listening history and playlists. They stay on your computer, and `.gitignore` keeps them out of git. Don't commit them.
- Anything people type into `/chat` is sent to Groq's servers. Tell your server members.
- Downloaded songs live in a temporary folder and are deleted after playing. Leftovers from a crash are cleaned up the next time the bot starts.

## Troubleshooting

**The bot crashes on start-up with an Opus error.**
Those two Opus lines near the top of `bot.py` only suit macOS with Homebrew. See [Opus path](#opus-path-important).

**The bot joins voice but nobody hears anything.**
This is almost always the `davey` package. Version 0.2.x is incompatible with discord.py 2.7.1: the bot appears to play (green speaking ring) but the audio can't be decrypted. Make sure you have 0.1.7:

```bash
pip install "davey>=0.1.7,<0.2"
pip show davey
```

**Slash commands don't appear.**
Wait a minute and press `Ctrl+R` in Discord. Make sure the bot was invited with the `applications.commands` scope (re-invite it with a new link from the URL Generator if not). Check the terminal for `Synced 24 slash commands.`

**`/play` fails, or you see "No supported JavaScript runtime" warnings.**
Install Deno, then fully restart your terminal or editor and run the bot from a terminal where `deno --version` works.

**Songs that used to work suddenly stop working.**
YouTube changes often. Update yt-dlp first:

```bash
pip install -U yt-dlp
```

**Embeds don't show (the bot sends nothing or plain text).**
The bot needs the **Embed Links** permission in that channel.

**`/chat` says it isn't set up, or the key was rejected.**
Put `GROQ_API_KEY` in `.env` (no quotes) and restart the bot.

**`/chat` says the request was rejected.**
The model may have been retired. Set `GROQ_MODEL` to a current model (see above).

**Every command is answered twice.**
Two copies of the bot are running (for example one in VS Code and one in a terminal). Stop one.

**`ffmpeg` or `deno` not found.**
Install it and fully restart your terminal so the PATH updates.

## Limitations

- Timers, queues, loop settings and chat memory are stored in memory, so restarting the bot clears them. Focus stats, settings, recent songs and playlists are saved to disk.
- Spotify links aren't supported because Spotify audio is DRM-protected.
- Downloading YouTube audio goes against YouTube's Terms of Service. This project is meant for learning and small private servers, not for a large public music bot.
- YouTube often blocks the IP addresses of cloud servers. Running the bot from a home connection works best.

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.