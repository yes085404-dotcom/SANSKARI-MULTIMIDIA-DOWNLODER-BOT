# Sanskari Multi Downloader Bot

Telegram media downloader bot (`@Sanskari_Multi_Downloader_Bot`) built with Python, Pyrogram, `yt-dlp`, `ffmpeg`, and `aiohttp` for Render Free Web Service.

## Included Files
- `bot.py` — Full bot implementation (MP4/MP3, quality selector, queue, live progress, auto-cleanup, `/save`, `/short`, `/addadmin`, `/revokeadmin`, `/removeadmin`, `/admins`, `/hosts`, `/status`, `/clean`, `/ping`, and HTTP health server).
- `Dockerfile` — Builds Python 3.11 slim image with `ffmpeg` installed.
- `requirements.txt` — Python dependencies.
- `render.yaml` — Optional Render Blueprint configuration.
- `.gitignore` — Ignores temporary/session/cache files.

## Required Render Environment Variables
- `API_ID`
- `API_HASH`
- `BOT_TOKEN`
- `OWNER_ID` (default fallback `8283878643`)
- `STORAGE_CHANNEL_ID` (optional; auto-detected on channel post or set via env)
- `BOT_USERNAME` (optional; auto-detected via `get_me()`)
