# Discord Focus & Music Bot

A Discord bot built with [discord.py](https://github.com/Rapptz/discord.py) that combines an AI chat command, music playback from YouTube and other sites, and a focus timer.

## Features

- **AI chat:** talk to a free [Groq](https://groq.com)-hosted model, with short per-user conversation memory
- **Music:** play, queue, pause, resume and skip songs from YouTube and other sites supported by [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- **Focus timer:** start a 20 to 120 minute timer and get pinged when it ends

## Commands

The prefix is `!`. Run `!help` in Discord for the same list.

| Command | Description |
| --- | --- |
| `!chat <message>` | Chat with the AI |
| `!chatreset` | Make the AI forget your conversation |
| `!play <link or search>` | Play a song, or add it to the queue |
| `!pause` / `!resume` | Pause or resume playback |
| `!skip` | Skip the current song |
| `!queue` | Show upcoming songs |
| `!stop` | Stop, clear the queue and leave the voice channel |
| `!focus <20-120>` | Start a focus timer in minutes (default 25) |
| `!focusleft` | Show time remaining |
| `!focusstop` | Cancel your timer |
| `!focusstats` | Show your focus totals, streak and session count |
| `!weeklychannel` | Set the channel for weekly focus reports (Manage Server permission) |
| `!weeklyreport` | Post the weekly focus report now (Manage Server permission) |

## Requirements

- Python 3.10 or newer (3.12+ recommended)
- [FFmpeg](https://ffmpeg.org/download.html) available on your PATH (Windows: `winget install ffmpeg`)
- [Deno](https://deno.com) so yt-dlp can extract YouTube audio (Windows: `winget install DenoLand.Deno`)
- A Discord bot token
- A free [Groq API key](https://console.groq.com/keys) (only needed for `!chat`)

After installing FFmpeg or Deno, restart your terminal or editor so it picks up the new PATH. You can check with `ffmpeg -version` and `deno --version`.

## Setup

### 1. Create the bot

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and create an application.
2. Open the **Bot** tab, reset and copy the token, and enable **Message Content Intent** under Privileged Gateway Intents.
3. Open **OAuth2 → URL Generator**. Select the `bot` scope, then these permissions: **View Channels**, **Send Messages**, **Connect** and **Speak**.
4. Open the generated URL and add the bot to your server.

### 2. Install

```bash
git clone https://github.com/<your-username>/discord-focus-music-bot.git
cd discord-focus-music-bot

python -m venv venv
# Windows:
venv\Scripts\activate
# macOS / Linux:
source venv/bin/activate

pip install -r requirements.txt
```

### 3. Configure

Create a `.env` file in the project root and add your token:

```
DISCORD_TOKEN=your_discord_bot_token_here
GROQ_API_KEY=your_groq_api_key_here
```

`GROQ_MODEL` is optional (the default is `openai/gpt-oss-120b`). Groq retires models from time to time, so if `!chat` says the request was rejected, pick a current model from the [Groq models page](https://console.groq.com/docs/models) and set it there. `openai/gpt-oss-20b` is a lighter, faster alternative.

Never commit `.env` or share your token. If it leaks, reset it in the Developer Portal immediately.

### 4. Run

```bash
python bot.py
```

Join a voice channel and try `!play lofi hip hop`.

## Troubleshooting

**The bot joins voice but nobody can hear it.**
This can be caused by `davey`. The project currently lists `davey==0.2.0`, but if that version is incompatible with discord.py 2.7.1 in your environment, the bot can appear to play (green speaking ring) while audio cannot be decrypted. Try 0.1.7:

```bash
pip install "davey>=0.1.7,<0.2"
pip show davey
```

**YouTube links fail, or you see a "No supported JavaScript runtime" warning.**
Install Deno, then fully restart your terminal or editor and run the bot from a terminal where `deno --version` works.

**Songs that used to work suddenly stop working.**
YouTube changes often. Update yt-dlp:

```bash
pip install -U yt-dlp
```

**`CommandRegistrationError: The command help is already an existing command`.**
The bot disables discord.py's built-in help (`help_command=None`) so it can use its own. Make sure that argument is still in the `commands.Bot(...)` call.

**`!chat` says it isn't set up, or the key was rejected.**
Make sure `GROQ_API_KEY` is in your `.env` file (no quotes) and restart the bot.

**The bot is online but ignores commands.**
Check that **Message Content Intent** is enabled in the Developer Portal, then restart the bot.

## Limitations

- Focus timers, queues and chat memory are stored in memory, so restarting the bot clears them. Completed and cancelled focus sessions lasting at least one minute are saved to `focus_data.json`, and the stats and weekly-report features use that persisted data.
- `!chat` sends users' messages to Groq's API, and the free tier has request and token limits that can change. The bot is not a substitute for professional support.
- Songs are downloaded to a temporary folder before playing (and deleted afterwards), so there is a short delay before each song starts. Live streams and videos longer than 2 hours are not supported.
- Spotify links are not supported because Spotify audio is DRM-protected.
- Streaming YouTube audio this way goes against YouTube's Terms of Service. This project is meant for learning and small private servers, not for running a large public music bot.

## Ideas for the future

- Slash command support
- Split commands into cogs (`music.py`, `focus.py`, `chat.py`)
- Move persisted focus data and server configuration to a database
- Per-server settings (custom prefix, allowed channels for `!chat`)

## License

Add a license of your choice (for example MIT) before publishing.