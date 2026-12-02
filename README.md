# Sanskari Multi Downloader Bot

Telegram media downloader bot (`@Sanskari_Multi_Downloader_Bot`) built on `python-telegram-bot` (Bot API polling + HTTP health port listener for Render Free Web Service), `yt-dlp`, `ffmpeg`, and `aiohttp`.

## Features Included
- `/start` (normal, deep-link `/save` and `/short` delivery, and single-use `adm_...` admin invite activation with message: **आपको Mr.Sanskari ने Admin बनाया है।**)
- `/save` (reply to media/video -> choose `1 Link = 1 Person` or `Unlimited`, copies to private storage channel, generates shareable bot link)
- `/short` (prompts **"कृपया वह लिंक भेजें"**, converts bot video link into a one-time use link)
- `/addadmin` (generates single-use `1 Link = 1 Person` admin invite link)
- `/revokeadmin` (shows invite links with `used` / `unused` status and `revoke` button for unused links)
- `/removeadmin` (lists admins with name, `@username`, and ID; `हाँ` / `नहीं` / `Cancel` confirmation; auto-deletes confirmation after 2s on `हाँ`)
- `/admins`, `/hosts`, `/status`, `/clean`, `/ping`
- Social links (`YouTube` Shorts & long videos, `Instagram`, `Facebook`) -> format choice (`🎬 MP4` -> quality `🔥 Best / Auto` to `144p` + `⬅️ Back` + `❌ Cancel`, or `🎵 MP3` direct)
- Multi-client YouTube fallback (`android_vr`, `ios`, `web_safari`, `tv_embedded`) + optional `YT_COOKIES_B64` support + Terabox / Diskwala / NotyDrive / DekhoTimes / FileNext / Flezen / VidBunker / direct link resolvers, queue, cancel button, and automatic `finally:` temp cleanup.
