# Musicxdy — Cobalt + Railway voice-chat music bot

## Architecture

- **Search:** yt-dlp flat search (`extract_flat`, `ytsearch1`) returns only the top
  video id, title, and duration. It does not request YouTube player streams.
- **Audio:** a private [Cobalt](https://github.com/imputnet/cobalt) service resolves
  the playable audio URL. No Google API key and no YouTube cookies are used.
- **Playback:** py-tgcalls streams the Cobalt URL with the highest audio quality
  supported by the installed version, plus FFmpeg reconnect flags.
- **Fallback:** optional Audius/SoundCloud providers when `ENABLE_ALTERNATE_SOURCES=1`.

Cobalt is a separate Railway service. The bot calls it through Railway private
networking; Cobalt does not need a public domain.

## Railway deployment

### 1. Cobalt service

1. Railway → **New → Empty Service** → **Deploy from Docker Image**.
2. Image: `ghcr.io/imputnet/cobalt:latest`
3. Service name: `cobalt`
4. Port: `9000`
5. Variables (minimum):
   - `API_PORT=9000`
   - `API_URL=http://cobalt.railway.internal:9000/`
   - `TUNNEL_LIFESPAN=3600`
   Optional for fewer rate-limit errors: `RATELIMIT_MAX=1000`,
   `SESSION_RATELIMIT_MAX=1000`, `TUNNEL_RATELIMIT_MAX=1000`.
6. Deploy and wait for the service to become healthy.

The bot service and Cobalt service must be in the **same Railway project**.

### 2. Bot service

1. Railway → **New → Deploy from GitHub repo** → select this repository.
2. Railway uses `nixpacks.toml` (Python + FFmpeg) and `Procfile` (`worker: python3 main.py`).
3. Add these variables:

```text
API_ID=...
API_HASH=...
BOT_TOKEN=...
STRING_SESSION=...
COBALT_API_URL=http://cobalt.railway.internal:9000/
```

Optional:

```text
AUDIO_QUALITY=studio
AUDIO_NORMALIZE=0
START_WATCHDOG=0
ENABLE_ALTERNATE_SOURCES=0
BOT_SERVICE_NAME=music
```

`SESSION_STRING` is accepted as a legacy alias for `STRING_SESSION`.
Never commit `.env`, `cookies.txt`, or a session string.

### 3. Verify

Open the bot service logs. A working deployment shows `starting bot.py` and
`Bot is running as @...`. If Cobalt is unreachable, the log shows
`youtube/cobalt: cobalt network error`.

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `API_ID` | yes | Telegram API id |
| `API_HASH` | yes | Telegram API hash |
| `BOT_TOKEN` | yes | BotFather bot token |
| `STRING_SESSION` | yes | Assistant user session (or legacy `SESSION_STRING`) |
| `COBALT_API_URL` | yes | Private Cobalt endpoint |
| `AUDIO_QUALITY` | no | `studio` (default), `high`, `medium`, `low` |
| `AUDIO_NORMALIZE` | no | `0` disables loudnorm |
| `START_WATCHDOG` | no | `0` avoids duplicate stream restarts |
| `ENABLE_ALTERNATE_SOURCES` | no | `1` enables Audius/SoundCloud fallback |
| `BOT_SERVICE_NAME` | no | Only this Railway service runs the bot |

## Commands

- `/mxplay <song or link>` / `/mxstartplay` — play or queue
- `/mxplayforce <song or link>` — replace current track
- `/mxpause`, `/mxresume`, `/mxskip`, `/mxprevious`
- `/mxstopplay`, `/mxloop`, `/mxshuffle`, `/mxqueue`
- `/mxseek <seconds|MM:SS|HH:MM:SS>`
- `/mxtestaudio` — test voice-chat audio

The assistant account must be in the group and the bot must be an admin with
invite-users permission.

## Local Windows run

```text
setup_windows.bat
fill_env.bat
start_windows.bat
```

For local use, set `COBALT_API_URL` to a reachable Cobalt instance. The default
Railway internal URL only works inside Railway.

## Limits

No architecture can guarantee zero YouTube blocks or unlimited searches. Cobalt
can still be rate-limited or blocked by YouTube, and not every track is available.
The bot does not bypass DRM, private videos, or login requirements.
