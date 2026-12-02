import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from urllib.parse import parse_qs, unquote, urlparse
import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import yt_dlp

# --- Config ---
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = int(os.environ.get("OWNER_ID", "8283878643"))
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").lstrip("@").strip()
STORAGE_CHANNEL_ENV = os.environ.get("STORAGE_CHANNEL_ID", "").strip()
YT_COOKIES_B64 = os.environ.get("YT_COOKIES_B64", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
STATE_FILE = os.path.join(tempfile.gettempdir(), "bot_runtime_state.json")
HAS_FFMPEG = shutil.which("ffmpeg") is not None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

SUPPORTED_HOSTS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "terabox.com",
    "1024terabox.com",
    "teraboxapp.com",
    "teraboxlink.com",
    "terasharelink.com",
    "diskwala.com",
    "notydrive.com",
    "dekhotimes.com",
    "filenext.com",
    "flezen.com",
    "vidbunker.com",
)

SOCIAL_HOSTS = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "facebook.com",
    "fb.watch",
)

QUALITY_OPTIONS = [
    ("🔥 Best / Auto", "best"),
    ("2160p (4K)", "2160"),
    ("1440p (2K)", "1440"),
    ("1080p (FHD)", "1080"),
    ("720p (HD)", "720"),
    ("480p", "480"),
    ("360p", "360"),
    ("240p", "240"),
    ("144p", "144"),
]

URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
MEDIA_EXT_PATTERN = re.compile(
    r"https?://[^\s<>\"']+\.(?:mp4|mkv|webm|mov|avi|m4v|mp3|m4a|ogg|opus|wav|zip|pdf|apk)(?:\?[^\s<>\"']*)?",
    re.IGNORECASE,
)


def default_state() -> dict:
  storage_id = None
  if STORAGE_CHANNEL_ENV:
    try:
      storage_id = int(STORAGE_CHANNEL_ENV)
    except ValueError:
      storage_id = STORAGE_CHANNEL_ENV
  return {
      "storage_channel": storage_id,
      "admins": {},
      "admin_invites": {},
      "saved_items": {},
      "short_links": {},
  }


def load_state() -> dict:
  base = default_state()
  if os.path.exists(STATE_FILE):
    try:
      with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
      if isinstance(data, dict):
        for k, v in data.items():
          if k in base:
            if (
                isinstance(base[k], dict)
                and isinstance(v, dict)
                and k != "storage_channel"
            ):
              base[k].update(v)
            else:
              base[k] = v
    except Exception:
      pass
  if base["storage_channel"] is None and STORAGE_CHANNEL_ENV:
    try:
      base["storage_channel"] = int(STORAGE_CHANNEL_ENV)
    except ValueError:
      base["storage_channel"] = STORAGE_CHANNEL_ENV
  return base


def save_state() -> None:
  try:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
      json.dump(state, f, ensure_ascii=False, indent=2)
  except Exception:
    pass


state = load_state()
link_queue: asyncio.Queue[dict] = asyncio.Queue()
pending_format_choice: dict[str, dict] = {}
pending_short_wait: set[int] = set()
pending_save_mode: dict[str, dict] = {}
temp_dirs: set[str] = set()
cancel_current = False
stats = {
    "completed": 0,
    "failed": 0,
    "current_url": None,
}


def is_owner(user_id: int | None) -> bool:
  return user_id == OWNER_ID


def is_admin_or_owner(user_id: int | None) -> bool:
  if user_id is None:
    return False
  if user_id == OWNER_ID:
    return True
  return str(user_id) in state["admins"]


def format_user_label(u) -> tuple[str, str]:
  if not u:
    return ("Unknown", "No Username")
  full_name = f"{u.first_name or ''} {u.last_name or ''}".strip()
  name = full_name or f"User_{u.id}"
  username = f"@{u.username}" if u.username else "No Username"
  return name, username


def main_keyboard() -> InlineKeyboardMarkup:
  return InlineKeyboardMarkup([
      [
          InlineKeyboardButton("📊 Status", callback_data="act_status"),
          InlineKeyboardButton("🧹 Clean", callback_data="act_clean"),
      ],
      [
          InlineKeyboardButton("❌ Cancel", callback_data="act_cancel"),
      ],
  ])


def format_choice_keyboard(token: str) -> InlineKeyboardMarkup:
  return InlineKeyboardMarkup([
      [
          InlineKeyboardButton("🎬 MP4", callback_data=f"fmt_mp4_{token}"),
          InlineKeyboardButton("🎵 MP3", callback_data=f"fmt_mp3_{token}"),
      ],
      [
          InlineKeyboardButton("❌ Cancel", callback_data=f"fmt_cancel_{token}"),
      ],
  ])


def quality_keyboard(token: str) -> InlineKeyboardMarkup:
  rows = []
  row = []
  for label, q_code in QUALITY_OPTIONS:
    row.append(InlineKeyboardButton(label, callback_data=f"qual_{q_code}_{token}"))
    if len(row) == 2:
      rows.append(row)
      row = []
  if row:
    rows.append(row)
  rows.append([
      InlineKeyboardButton("⬅️ Back", callback_data=f"fmt_back_{token}"),
      InlineKeyboardButton("❌ Cancel", callback_data=f"fmt_cancel_{token}"),
  ])
  return InlineKeyboardMarkup(rows)


def extract_urls(text: str | None) -> list[str]:
  if not text:
    return []
  found = URL_PATTERN.findall(text)
  cleaned = []
  for u in found:
    u = u.rstrip(").,]>\"'")
    if u not in cleaned:
      cleaned.append(u)
  return cleaned


def is_social_url(url: str) -> bool:
  host = (urlparse(url).hostname or "").lower()
  return any(host == h or host.endswith("." + h) for h in SOCIAL_HOSTS)


def is_youtube_url(url: str) -> bool:
  host = (urlparse(url).hostname or "").lower()
  return host in ("youtube.com", "youtu.be", "m.youtube.com") or host.endswith(
      ".youtube.com"
  )


def human_size(num_bytes: float | int) -> str:
  num = float(num_bytes)
  for unit in ("B", "KB", "MB", "GB"):
    if num < 1024.0:
      return f"{num:.1f} {unit}"
    num /= 1024.0
  return f"{num:.1f} TB"


def format_eta(seconds: float) -> str:
  if seconds <= 0 or seconds == float("inf"):
    return "0s"
  s = int(seconds)
  m, sec = divmod(s, 60)
  h, m = divmod(m, 60)
  if h:
    return f"{h}h {m}m {sec}s"
  if m:
    return f"{m}m {sec}s"
  return f"{sec}s"


def cleanup_path(path: str | None) -> None:
  if not path:
    return
  try:
    if os.path.isdir(path):
      shutil.rmtree(path, ignore_errors=True)
      temp_dirs.discard(path)
    elif os.path.exists(path):
      os.remove(path)
  except Exception:
    pass


def cleanup_all_temps() -> int:
  removed = 0
  for d in list(temp_dirs):
    if os.path.exists(d):
      shutil.rmtree(d, ignore_errors=True)
      removed += 1
    temp_dirs.discard(d)
  tmp_root = tempfile.gettempdir()
  for name in os.listdir(tmp_root):
    if name.startswith("dl_clean_"):
      full = os.path.join(tmp_root, name)
      shutil.rmtree(full, ignore_errors=True)
      removed += 1
  return removed


async def safe_edit_message(
    bot, chat_id: int, message_id: int, text: str, markup=None
) -> None:
  try:
    await bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        reply_markup=markup,
        disable_web_page_preview=True,
    )
  except RetryAfter as e:
    await asyncio.sleep(float(e.retry_after) + 1.0)
  except BadRequest as e:
    if "Message is not modified" not in str(e):
      pass
  except Exception:
    pass


async def safe_delete_message(bot, chat_id: int, message_id: int) -> None:
  try:
    await bot.delete_message(chat_id=chat_id, message_id=message_id)
  except Exception:
    pass


async def resolve_bot_username(context: ContextTypes.DEFAULT_TYPE) -> str:
  global BOT_USERNAME
  if BOT_USERNAME:
    return BOT_USERNAME
  me = await context.bot.get_me()
  BOT_USERNAME = (me.username or "").lstrip("@")
  return BOT_USERNAME


def _prepare_cookie_file() -> str | None:
  if not YT_COOKIES_B64:
    return None
  try:
    raw = base64.b64decode(YT_COOKIES_B64)
    cpath = os.path.join(tempfile.gettempdir(), "yt_runtime_cookies.txt")
    with open(cpath, "wb") as cf:
      cf.write(raw)
    return cpath
  except Exception:
    return None


def _extract_candidate_media_urls(html_text: str, base_url: str) -> list[str]:
  candidates: list[str] = []
  for m in MEDIA_EXT_PATTERN.findall(html_text):
    u = unquote(m.replace("\\/", "/").replace("&amp;", "&"))
    if u not in candidates:
      candidates.append(u)

  pattern = r'(?:url|src|file|link|download)["\']?\s*[:=]\s*["\'](https?://[^"\'<>\s]+)'
  for m in re.findall(pattern, html_text, flags=re.IGNORECASE):
    u = unquote(m.replace("\\/", "/").replace("&amp;", "&"))
    if any(
        ext in u.lower()
        for ext in (
            ".mp4",
            ".m3u8",
            ".mpd",
            ".mkv",
            ".webm",
            "download",
            "stream",
            "terabox",
            "diskwala",
        )
    ):
      if u not in candidates:
        candidates.append(u)

  parsed = urlparse(base_url)
  qs = parse_qs(parsed.query)
  for key in ("url", "link", "download", "file", "d", "surl"):
    for val in qs.get(key, []):
      val_u = unquote(val)
      if val_u.startswith("http://") or val_u.startswith("https://"):
        if val_u not in candidates:
          candidates.append(val_u)
  return candidates


async def download_with_aiohttp(
    url: str,
    out_dir: str,
    bot,
    status_chat_id: int,
    status_msg_id: int,
    label: str,
    allow_page_scrape: bool = False,
) -> str | None:
  headers = {
      "User-Agent": (
          "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
      ),
      "Accept": "*/*",
      "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
  }
  last_update = 0.0
  start_t = time.time()

  timeout = aiohttp.ClientTimeout(total=1800, connect=30)
  async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
    async with session.get(url, allow_redirects=True) as resp:
      if resp.status >= 400:
        return None
      content_type = (resp.headers.get("Content-Type") or "").lower()
      cd = (resp.headers.get("Content-Disposition") or "").lower()

      if "text/html" in content_type and "attachment" not in cd:
        if allow_page_scrape:
          html_body = await resp.text(errors="ignore")
          scraped_urls = _extract_candidate_media_urls(html_body, str(resp.url))
          for cand in scraped_urls:
            if cand == url:
              continue
            nested = await download_with_aiohttp(
                cand,
                out_dir,
                bot,
                status_chat_id,
                status_msg_id,
                label,
                allow_page_scrape=False,
            )
            if nested:
              return nested
        return None

      total = int(resp.headers.get("Content-Length") or 0)
      fname = "media_file.mp4"
      m = re.search(r'filename="?([^";]+)"?', cd)
      if m:
        fname = os.path.basename(m.group(1).strip())
      else:
        parsed_name = os.path.basename(urlparse(str(resp.url)).path)
        if parsed_name and "." in parsed_name:
          fname = parsed_name

      fname = re.sub(r'[\\/*?:"<>|]+', "_", fname)
      out_path = os.path.join(out_dir, fname)
      downloaded = 0

      with open(out_path, "wb") as f:
        async for chunk in resp.content.iter_chunked(1024 * 512):
          if cancel_current:
            raise asyncio.CancelledError("Cancelled")
          if not chunk:
            continue
          f.write(chunk)
          downloaded += len(chunk)

          now = time.time()
          if now - last_update >= 1.5:
            last_update = now
            elapsed = max(now - start_t, 0.1)
            speed = downloaded / elapsed
            if total > 0:
              pct = min((downloaded / total) * 100.0, 100.0)
              eta = format_eta((total - downloaded) / max(speed, 1.0))
              size_txt = f"{human_size(downloaded)} / {human_size(total)}"
            else:
              pct = 0.0
              eta = "..."
              size_txt = human_size(downloaded)

            await safe_edit_message(
                bot,
                status_chat_id,
                status_msg_id,
                f"{label}\n"
                f"Progress: {pct:.1f}%\n"
                f"Size: {size_txt}\n"
                f"Speed: {human_size(speed)}/s | ETA: {eta}",
                main_keyboard(),
            )

      if os.path.exists(out_path) and os.path.getsize(out_path) > 1024:
        return out_path
      cleanup_path(out_path)
      return None


def _build_ydl_opts(
    url: str,
    out_dir: str,
    mode: str,
    quality: str,
    cookie_path: str | None,
    clients: list[str] | None = None,
) -> dict:
  if mode == "mp3":
    opts = {
        "outtmpl": os.path.join(out_dir, "%(title).80s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
    }
    if HAS_FFMPEG:
      opts["postprocessors"] = [{
          "key": "FFmpegExtractAudio",
          "preferredcodec": "mp3",
          "preferredquality": "192",
      }]
  else:
    if quality == "best":
      fmt_str = (
          "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
          if HAS_FFMPEG
          else "best[ext=mp4]/best"
      )
    else:
      fmt_str = (
          f"bestvideo[height<={quality}][ext=mp4]+bestaudio[ext=m4a]/"
          f"best[height<={quality}][ext=mp4]/best[height<={quality}]/best"
          if HAS_FFMPEG
          else f"best[height<={quality}][ext=mp4]/best[height<={quality}]/best[ext=mp4]/best"
      )
    opts = {
        "outtmpl": os.path.join(out_dir, "%(title).80s.%(ext)s"),
        "format": fmt_str,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
    }

  if clients and is_youtube_url(url):
    opts["extractor_args"] = {"youtube": {"player_client": clients}}
  if cookie_path:
    opts["cookiefile"] = cookie_path
  return opts


def _find_downloaded_file(
    out_dir: str, prepared: str | None, mode: str
) -> str | None:
  if prepared:
    if mode == "mp3":
      mp3_cand = os.path.splitext(prepared)[0] + ".mp3"
      if os.path.exists(mp3_cand) and os.path.getsize(mp3_cand) > 0:
        return mp3_cand
    mp4_cand = os.path.splitext(prepared)[0] + ".mp4"
    if (
        mode == "mp4"
        and os.path.exists(mp4_cand)
        and os.path.getsize(mp4_cand) > 0
    ):
      return mp4_cand
    if os.path.exists(prepared) and os.path.getsize(prepared) > 0:
      return prepared

  for f in os.listdir(out_dir):
    p = os.path.join(out_dir, f)
    if (
        os.path.isfile(p)
        and not p.endswith((".part", ".ytdl", ".temp"))
        and os.path.getsize(p) > 0
    ):
      return p
  return None


def _run_yt_dlp(
    url: str, out_dir: str, mode: str = "mp4", quality: str = "best"
) -> str | None:
  cookie_path = _prepare_cookie_file()
  client_batches = (
      [["android_vr", "ios"], ["web_safari", "tv_embedded"], None]
      if is_youtube_url(url)
      else [None]
  )
  last_exc: Exception | None = None

  for clients in client_batches:
    ydl_opts = _build_ydl_opts(url, out_dir, mode, quality, cookie_path, clients)
    try:
      with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
          continue
        prepared = ydl.prepare_filename(info)
        found = _find_downloaded_file(out_dir, prepared, mode)
        if found:
          return found
    except Exception as exc:
      last_exc = exc
      continue

  if last_exc:
    raise last_exc
  return None


async def resolve_and_download(
    job: dict, out_dir: str, bot, status_chat_id: int, status_msg_id: int
) -> str | None:
  url = job["url"]
  mode = job.get("mode", "mp4")
  quality = job.get("quality", "best")

  if mode == "auto" and not is_social_url(url):
    direct_path = await download_with_aiohttp(
        url,
        out_dir,
        bot,
        status_chat_id,
        status_msg_id,
        "Downloading...",
        allow_page_scrape=True,
    )
    if direct_path:
      return direct_path

  if cancel_current:
    raise asyncio.CancelledError("Cancelled")

  await safe_edit_message(
      bot,
      status_chat_id,
      status_msg_id,
      "Resolving stream / downloading...",
      main_keyboard(),
  )
  loop = asyncio.get_running_loop()
  effective_mode = "mp3" if mode == "mp3" else "mp4"
  effective_quality = quality if mode == "mp4" else "best"
  try:
    yt_path = await loop.run_in_executor(
        None, _run_yt_dlp, url, out_dir, effective_mode, effective_quality
    )
    if yt_path and os.path.exists(yt_path):
      return yt_path
  except Exception:
    if mode not in ("mp4", "auto"):
      raise

  if mode in ("mp4", "auto"):
    return await download_with_aiohttp(
        url,
        out_dir,
        bot,
        status_chat_id,
        status_msg_id,
        "Downloading...",
        allow_page_scrape=True,
    )
  return None


async def handle_job(job: dict, bot) -> None:
  global cancel_current
  cancel_current = False
  url = job["url"]
  target_chat_id = job["chat_id"]
  stats["current_url"] = url

  status_msg = await bot.send_message(
      chat_id=target_chat_id,
      text=f"Processing...\n{url}",
      reply_markup=main_keyboard(),
      disable_web_page_preview=True,
  )

  work_dir = tempfile.mkdtemp(prefix="dl_clean_")
  temp_dirs.add(work_dir)
  file_path: str | None = None

  try:
    last_err: Exception | None = None
    for attempt in range(1, 3):
      if cancel_current:
        raise asyncio.CancelledError("Cancelled")
      try:
        if attempt > 1:
          await safe_edit_message(
              bot,
              target_chat_id,
              status_msg.message_id,
              f"Retrying ({attempt}/2)...",
              main_keyboard(),
          )
        file_path = await resolve_and_download(
            job, work_dir, bot, target_chat_id, status_msg.message_id
        )
        if file_path and os.path.exists(file_path):
          break
      except asyncio.CancelledError:
        raise
      except Exception as e:
        last_err = e
        file_path = None
        await asyncio.sleep(1.5)

    if not file_path or not os.path.exists(file_path):
      err_txt = f"\nReason: {last_err}" if last_err else ""
      await safe_edit_message(
          bot,
          target_chat_id,
          status_msg.message_id,
          f"Could not download from link.{err_txt}",
          main_keyboard(),
      )
      stats["failed"] += 1
      return

    await safe_edit_message(
        bot,
        target_chat_id,
        status_msg.message_id,
        f"Uploading...\nFile: {os.path.basename(file_path)}\nSize: {human_size(os.path.getsize(file_path))}",
        main_keyboard(),
    )

    clean_name = os.path.basename(file_path)
    low = file_path.lower()

    with open(file_path, "rb") as f_obj:
      if low.endswith(".mp3") or (
          job.get("mode") == "mp3"
          and low.endswith((".mp3", ".m4a", ".ogg", ".opus", ".wav"))
      ):
        await bot.send_audio(
            chat_id=target_chat_id,
            audio=f_obj,
            filename=clean_name,
            caption=clean_name,
            read_timeout=300,
            write_timeout=300,
            connect_timeout=60,
        )
      elif low.endswith((".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")):
        await bot.send_video(
            chat_id=target_chat_id,
            video=f_obj,
            filename=clean_name,
            caption=clean_name,
            supports_streaming=True,
            read_timeout=300,
            write_timeout=300,
            connect_timeout=60,
        )
      else:
        await bot.send_document(
            chat_id=target_chat_id,
            document=f_obj,
            filename=clean_name,
            caption=clean_name,
            read_timeout=300,
            write_timeout=300,
            connect_timeout=60,
        )

    stats["completed"] += 1
    await safe_edit_message(
        bot,
        target_chat_id,
        status_msg.message_id,
        "Done. Send next link anytime.",
        main_keyboard(),
    )

  except asyncio.CancelledError:
    stats["failed"] += 1
    await safe_edit_message(
        bot,
        target_chat_id,
        status_msg.message_id,
        "Cancelled and temp files deleted.",
        main_keyboard(),
    )
  except Exception as e:
    stats["failed"] += 1
    await safe_edit_message(
        bot,
        target_chat_id,
        status_msg.message_id,
        f"Error: {e}",
        main_keyboard(),
    )
  finally:
    cleanup_path(file_path)
    cleanup_path(work_dir)
    stats["current_url"] = None


async def queue_worker(bot) -> None:
  while True:
    job = await link_queue.get()
    try:
      await handle_job(job, bot)
    finally:
      link_queue.task_done()


def build_status_text() -> str:
  disk = shutil.disk_usage(tempfile.gettempdir())
  free_txt = human_size(disk.free)
  total_txt = human_size(disk.total)
  cur = stats["current_url"] or "None"
  ch = state.get("storage_channel") or "Not Set"
  ff_txt = "Ready" if HAS_FFMPEG else "Missing"
  ck_txt = "Loaded" if YT_COOKIES_B64 else "None"
  return (
      f"Status\n"
      f"Queue: {link_queue.qsize()} | Active: {cur}\n"
      f"Completed: {stats['completed']} | Failed: {stats['failed']}\n"
      f"FFmpeg (MP3/HD): {ff_txt} | Cookies: {ck_txt}\n"
      f"Storage Channel: {ch}\n"
      f"Temp Folders: {len(temp_dirs)}\n"
      f"Disk Free: {free_txt} / {total_txt}"
  )


def extract_code_from_arg(arg_text: str) -> str | None:
  arg_text = arg_text.strip()
  if "start=" in arg_text:
    part = arg_text.split("start=", 1)[1]
    return part.split("&", 1)[0].strip()
  if arg_text.startswith("https://t.me/") or arg_text.startswith(
      "http://t.me/"
  ):
    tail = arg_text.rstrip("/").split("/")[-1]
    if tail and not tail.startswith("?"):
      return tail
  return arg_text or None


async def deliver_saved_code(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, code: str
) -> bool:
  short_entry = state["short_links"].get(code)
  if short_entry:
    if short_entry.get("used"):
      await context.bot.send_message(
          chat_id=chat_id, text="यह one-time लिंक पहले ही इस्तेमाल हो चुका है।"
      )
      return True
    short_entry["used"] = True
    short_entry["used_by"] = user_id
    save_state()
    target_code = short_entry["target_code"]
    saved = state["saved_items"].get(target_code)
    if not saved:
      await context.bot.send_message(
          chat_id=chat_id, text="सेव किया गया वीडियो नहीं मिला।"
      )
      return True
    try:
      await context.bot.copy_message(
          chat_id=chat_id,
          from_chat_id=saved["chat_id"],
          message_id=saved["message_id"],
      )
    except Exception as e:
      await context.bot.send_message(
          chat_id=chat_id, text=f"वीडियो भेजने में त्रुटि: {e}"
      )
    return True

  saved = state["saved_items"].get(code)
  if not saved:
    return False

  if saved.get("mode") == "single":
    if saved.get("used"):
      await context.bot.send_message(
          chat_id=chat_id,
          text="यह लिंक केवल एक व्यक्ति के लिए था और इस्तेमाल हो चुका है।",
      )
      return True
    saved["used"] = True
    saved["used_by"] = user_id
    save_state()

  try:
    await context.bot.copy_message(
        chat_id=chat_id,
        from_chat_id=saved["chat_id"],
        message_id=saved["message_id"],
    )
  except Exception as e:
    await context.bot.send_message(
        chat_id=chat_id, text=f"वीडियो भेजने में त्रुटि: {e}"
    )
  return True


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user:
    return
  uid = user.id
  payload = context.args[0].strip() if context.args else ""

  if payload.startswith("adm_"):
    inv = state["admin_invites"].get(payload)
    if not inv or inv.get("revoked"):
      await msg.reply_text("यह Admin लिंक अमान्य या रद्द कर दिया गया है।")
      return
    if inv.get("used"):
      await msg.reply_text("यह Admin लिंक पहले ही इस्तेमाल हो चुका है।")
      return

    inv["used"] = True
    inv["used_by"] = uid
    name, uname = format_user_label(user)
    state["admins"][str(uid)] = {
        "id": uid,
        "name": name,
        "username": uname,
    }
    save_state()
    await msg.reply_text(
        "आपको Mr.Sanskari ने Admin बनाया है।",
        reply_markup=main_keyboard(),
    )
    return

  if payload:
    handled = await deliver_saved_code(context, msg.chat_id, uid, payload)
    if handled:
      return

  if not is_admin_or_owner(uid):
    return

  await msg.reply_text(
      "यहाँ कोई भी सपोर्टेड लिंक भेजें।\n\n"
      "लिंक भेजते ही प्रोसेस शुरू होगा, वीडियो/ऑडियो सीधे आपको मिल जाएगा, "
      "और सर्वर की अस्थायी फ़ाइल तुरंत डिलीट हो जाएगी। उसके बाद आप अगला लिंक भेज सकते हैं।",
      reply_markup=main_keyboard(),
  )


async def cmd_save(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  reply = msg.reply_to_message
  if not reply or not (
      reply.video
      or reply.document
      or reply.animation
      or reply.audio
      or reply.voice
      or reply.video_note
  ):
    await msg.reply_text("कृपया किसी वीडियो/मीडिया मैसेज के reply में /save भेजें।")
    return

  token = secrets.token_hex(5)
  pending_save_mode[token] = {
      "owner_chat_id": msg.chat_id,
      "source_chat_id": reply.chat_id,
      "source_msg_id": reply.message_id,
  }
  kb = InlineKeyboardMarkup([
      [
          InlineKeyboardButton(
              "1 Link = 1 Person", callback_data=f"savemode_single_{token}"
          ),
          InlineKeyboardButton(
              "Unlimited", callback_data=f"savemode_unlim_{token}"
          ),
      ],
      [
          InlineKeyboardButton("❌ Cancel", callback_data=f"savemode_cancel_{token}"),
      ],
  ])
  await msg.reply_text("इस सेव लिंक का प्रकार चुनें:", reply_markup=kb)


async def cmd_short(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  pending_short_wait.add(user.id)
  await msg.reply_text("कृपया वह लिंक भेजें")


async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_owner(user.id):
    return
  token = "adm_" + secrets.token_urlsafe(8)
  state["admin_invites"][token] = {
      "created_at": time.time(),
      "used": False,
      "used_by": None,
      "revoked": False,
  }
  save_state()
  b_user = await resolve_bot_username(context)
  link = f"https://t.me/{b_user}?start={token}" if b_user else f"/start {token}"
  await msg.reply_text(f"Unique Single-Use Admin Link (1 Link = 1 Person):\n{link}")


async def cmd_revokeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_owner(user.id):
    return
  invites = state["admin_invites"]
  if not invites:
    await msg.reply_text("कोई invite link मौजूद नहीं है।")
    return

  buttons = []
  idx = 1
  for tok, info in invites.items():
    if info.get("revoked"):
      status_lbl = "revoked"
    elif info.get("used"):
      status_lbl = "used"
    else:
      status_lbl = "unused"

    buttons.append([
        InlineKeyboardButton(f"#{idx} ({tok[:10]}...)", callback_data=f"inv_info_{tok}")
    ])
    buttons.append([
        InlineKeyboardButton(status_lbl, callback_data=f"inv_st_{tok}")
    ])
    if status_lbl == "unused":
      buttons.append([
          InlineKeyboardButton("revoke", callback_data=f"inv_rev_{tok}")
      ])
    idx += 1

  await msg.reply_text("Admin Invite Links:", reply_markup=InlineKeyboardMarkup(buttons))


async def cmd_removeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_owner(user.id):
    return
  admins = state["admins"]
  if not admins:
    await msg.reply_text("कोई admin मौजूद नहीं है।")
    return

  buttons = []
  for uid_str, adm in admins.items():
    label = f"{adm.get('name')} ({adm.get('username')}) — {adm.get('id')}"
    buttons.append([
        InlineKeyboardButton(label, callback_data=f"rmadm_pick_{uid_str}")
    ])

  await msg.reply_text("हटाने के लिए Admin चुनें:", reply_markup=InlineKeyboardMarkup(buttons))


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  admins = state["admins"]
  if not admins:
    await msg.reply_text("अभी कोई admin नहीं जुड़ा है।")
    return
  lines = [
      f"• {a.get('name')} ({a.get('username')}) — {a.get('id')}"
      for a in admins.values()
  ]
  await msg.reply_text("Admins:\n" + "\n".join(lines))


async def cmd_hosts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  lines = "\n".join(f"- {h}" for h in SUPPORTED_HOSTS)
  await msg.reply_text(f"Supported Hosts:\n{lines}", reply_markup=main_keyboard())


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  await msg.reply_text(build_status_text(), reply_markup=main_keyboard())


async def cmd_clean(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  removed = cleanup_all_temps()
  await msg.reply_text(
      f"Cleaned {removed} temporary item(s).", reply_markup=main_keyboard()
  )


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return
  t0 = time.time()
  m = await msg.reply_text("Pinging...")
  ms = int((time.time() - t0) * 1000)
  await safe_edit_message(
      context.bot, m.chat_id, m.message_id, f"Pong: {ms} ms", main_keyboard()
  )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  global cancel_current
  query = update.callback_query
  if not query or not query.message:
    return
  user = query.from_user
  uid = user.id if user else None
  if not is_admin_or_owner(uid):
    await query.answer("Authorized नहीं है।", show_alert=True)
    return

  data = query.data or ""
  chat_id = query.message.chat_id
  msg_id = query.message.message_id

  if data == "act_status":
    await query.answer()
    await safe_edit_message(
        context.bot, chat_id, msg_id, build_status_text(), main_keyboard()
    )
    return
  if data == "act_clean":
    removed = cleanup_all_temps()
    await query.answer(f"Cleaned {removed}", show_alert=False)
    await safe_edit_message(
        context.bot,
        chat_id,
        msg_id,
        f"Cleaned {removed} temporary item(s).",
        main_keyboard(),
    )
    return
  if data == "act_cancel":
    cancel_current = True
    await query.answer("Cancelling...", show_alert=False)
    return

  if data.startswith("fmt_mp3_"):
    tok = data[len("fmt_mp3_") :]
    entry = pending_format_choice.pop(tok, None)
    await safe_delete_message(context.bot, chat_id, msg_id)
    if entry:
      await link_queue.put({
          "url": entry["url"],
          "chat_id": entry["chat_id"],
          "mode": "mp3",
          "quality": "best",
      })
    await query.answer()
    return

  if data.startswith("fmt_mp4_"):
    tok = data[len("fmt_mp4_") :]
    if tok not in pending_format_choice:
      await safe_delete_message(context.bot, chat_id, msg_id)
      await query.answer()
      return
    await query.answer()
    await safe_edit_message(
        context.bot, chat_id, msg_id, "MP4 Quality चुनें:", quality_keyboard(tok)
    )
    return

  if data.startswith("fmt_back_"):
    tok = data[len("fmt_back_") :]
    if tok not in pending_format_choice:
      await safe_delete_message(context.bot, chat_id, msg_id)
      await query.answer()
      return
    await query.answer()
    await safe_edit_message(
        context.bot,
        chat_id,
        msg_id,
        "Format चुनें:",
        format_choice_keyboard(tok),
    )
    return

  if data.startswith("fmt_cancel_"):
    tok = data[len("fmt_cancel_") :]
    pending_format_choice.pop(tok, None)
    await safe_delete_message(context.bot, chat_id, msg_id)
    await query.answer("Cancelled")
    return

  if data.startswith("qual_"):
    rest = data[len("qual_") :]
    q_code, tok = rest.split("_", 1)
    entry = pending_format_choice.pop(tok, None)
    await safe_delete_message(context.bot, chat_id, msg_id)
    if entry:
      await link_queue.put({
          "url": entry["url"],
          "chat_id": entry["chat_id"],
          "mode": "mp4",
          "quality": q_code,
      })
    await query.answer()
    return

  if data.startswith("savemode_single_") or data.startswith("savemode_unlim_"):
    is_single = data.startswith("savemode_single_")
    tok = (
        data[len("savemode_single_") :]
        if is_single
        else data[len("savemode_unlim_") :]
    )
    pend = pending_save_mode.pop(tok, None)
    await safe_delete_message(context.bot, chat_id, msg_id)
    if not pend:
      await query.answer()
      return

    storage_ch = state.get("storage_channel")
    if not storage_ch:
      await context.bot.send_message(
          chat_id=pend["owner_chat_id"],
          text=(
              "Storage Channel सेट नहीं है। Bot को अपने private channel में Admin"
              " बनाएं और channel में एक मैसेज डालें (या STORAGE_CHANNEL_ID भरें)।"
          ),
      )
      await query.answer()
      return

    try:
      copied = await context.bot.copy_message(
          chat_id=storage_ch,
          from_chat_id=pend["source_chat_id"],
          message_id=pend["source_msg_id"],
      )
      code = secrets.token_urlsafe(6)
      state["saved_items"][code] = {
          "chat_id": storage_ch,
          "message_id": copied.message_id,
          "mode": "single" if is_single else "unlimited",
          "used": False,
          "used_by": None,
      }
      save_state()
      b_user = await resolve_bot_username(context)
      link = f"https://t.me/{b_user}?start={code}" if b_user else f"/start {code}"
      mode_txt = "1 Link = 1 Person" if is_single else "Unlimited"
      await context.bot.send_message(
          chat_id=pend["owner_chat_id"],
          text=f"Saved ({mode_txt}):\n{link}",
      )
    except Exception as e:
      await context.bot.send_message(
          chat_id=pend["owner_chat_id"], text=f"Save करने में त्रुटि: {e}"
      )
    await query.answer()
    return

  if data.startswith("savemode_cancel_"):
    tok = data[len("savemode_cancel_") :]
    pending_save_mode.pop(tok, None)
    await safe_delete_message(context.bot, chat_id, msg_id)
    await query.answer("Cancelled")
    return

  if data.startswith("inv_rev_"):
    if not is_owner(uid):
      await query.answer("सिर्फ Owner के लिए।", show_alert=True)
      return
    tok = data[len("inv_rev_") :]
    inv = state["admin_invites"].get(tok)
    if inv and not inv.get("used"):
      inv["revoked"] = True
      save_state()
      await query.answer("Invite link revoked.", show_alert=False)
      await safe_edit_message(
          context.bot, chat_id, msg_id, "Invite link बंद कर दिया गया है।"
      )
    else:
      await query.answer("यह लिंक revoke नहीं हो सकता।", show_alert=True)
    return

  if data.startswith("inv_st_") or data.startswith("inv_info_"):
    await query.answer()
    return

  if data.startswith("rmadm_pick_"):
    if not is_owner(uid):
      await query.answer("सिर्फ Owner के लिए।", show_alert=True)
      return
    target_uid = data[len("rmadm_pick_") :]
    adm = state["admins"].get(target_uid)
    if not adm:
      await query.answer("Admin नहीं मिला।", show_alert=True)
      return
    conf_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("हाँ", callback_data=f"rmadm_yes_{target_uid}"),
            InlineKeyboardButton("नहीं", callback_data=f"rmadm_no_{target_uid}"),
            InlineKeyboardButton("Cancel", callback_data="rmadm_cancel"),
        ]
    ])
    await safe_edit_message(
        context.bot,
        chat_id,
        msg_id,
        f"{adm.get('name')} ({adm.get('username')}) — {adm.get('id')}\n\n"
        "क्या आप इसे admin के पद से हटाना चाहते हैं?",
        conf_kb,
    )
    await query.answer()
    return

  if data.startswith("rmadm_yes_"):
    if not is_owner(uid):
      await query.answer("सिर्फ Owner के लिए।", show_alert=True)
      return
    target_uid = data[len("rmadm_yes_") :]
    adm = state["admins"].pop(target_uid, None)
    save_state()
    if adm:
      msg_txt = (
          f"आपने {adm.get('name')} ({adm.get('username')}) – {adm.get('id')} "
          "को हटा दिया है admin पद से।"
      )
    else:
      msg_txt = "Admin हटा दिया गया है।"
    await safe_edit_message(context.bot, chat_id, msg_id, msg_txt)
    await query.answer()
    await asyncio.sleep(2)
    await safe_delete_message(context.bot, chat_id, msg_id)
    return

  if data.startswith("rmadm_no_") or data == "rmadm_cancel":
    await safe_delete_message(context.bot, chat_id, msg_id)
    await query.answer("Cancelled")
    return


async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message or update.channel_post
  if state.get("storage_channel") is None and msg and msg.chat:
    state["storage_channel"] = msg.chat.id
    save_state()


async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
  msg = update.effective_message
  user = update.effective_user
  if not msg or not user or not is_admin_or_owner(user.id):
    return

  uid = user.id
  txt = (msg.text or "").strip()

  if uid in pending_short_wait:
    pending_short_wait.discard(uid)
    code = extract_code_from_arg(txt)
    if not code or code not in state["saved_items"]:
      await msg.reply_text("कृपया इस bot द्वारा बनाया गया वैध वीडियो लिंक भेजें।")
      return
    short_tok = "sh_" + secrets.token_urlsafe(7)
    state["short_links"][short_tok] = {
        "target_code": code,
        "used": False,
        "used_by": None,
    }
    save_state()
    b_user = await resolve_bot_username(context)
    one_time_url = (
        f"https://t.me/{b_user}?start={short_tok}"
        if b_user
        else f"/start {short_tok}"
    )
    await msg.reply_text(f"One-Time Use Link:\n{one_time_url}")
    return

  urls = extract_urls(txt)
  if not urls:
    return

  for u in urls:
    if is_social_url(u):
      tok = secrets.token_hex(6)
      pending_format_choice[tok] = {
          "url": u,
          "chat_id": msg.chat_id,
      }
      await msg.reply_text(
          "Format चुनें:", reply_markup=format_choice_keyboard(tok)
      )
    else:
      await link_queue.put({
          "url": u,
          "chat_id": msg.chat_id,
          "mode": "auto",
          "quality": "best",
      })
      if link_queue.qsize() > 1:
        await msg.reply_text(
            f"Added to queue (Position: {link_queue.qsize()}).",
            reply_markup=main_keyboard(),
        )


async def start_http_health_server() -> asyncio.AbstractServer:
  async def handle_client(
      reader: asyncio.StreamReader, writer: asyncio.StreamWriter
  ) -> None:
    try:
      await reader.read(1024)
      body = b"OK"
      response = (
          b"HTTP/1.1 200 OK\r\n"
          b"Content-Type: text/plain; charset=utf-8\r\n"
          + f"Content-Length: {len(body)}\r\n".encode("ascii")
          + b"Connection: close\r\n\r\n"
          + body
      )
      writer.write(response)
      await writer.drain()
    except Exception:
      pass
    finally:
      try:
        writer.close()
        await writer.wait_closed()
      except Exception:
        pass

  server = await asyncio.start_server(handle_client, host="0.0.0.0", port=PORT)
  logging.info(f"HTTP health server listening on 0.0.0.0:{PORT}")
  return server


async def run_all() -> None:
  if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")

  cleanup_all_temps()
  server = await start_http_health_server()

  ptb_app = (
      Application.builder()
      .token(BOT_TOKEN)
      .concurrent_updates(True)
      .build()
  )

  ptb_app.add_handler(CommandHandler("start", cmd_start))
  ptb_app.add_handler(CommandHandler("save", cmd_save))
  ptb_app.add_handler(CommandHandler("short", cmd_short))
  ptb_app.add_handler(CommandHandler("addadmin", cmd_addadmin))
  ptb_app.add_handler(CommandHandler("revokeadmin", cmd_revokeadmin))
  ptb_app.add_handler(CommandHandler("removeadmin", cmd_removeadmin))
  ptb_app.add_handler(CommandHandler("admins", cmd_admins))
  ptb_app.add_handler(CommandHandler("hosts", cmd_hosts))
  ptb_app.add_handler(CommandHandler("status", cmd_status))
  ptb_app.add_handler(CommandHandler("clean", cmd_clean))
  ptb_app.add_handler(CommandHandler("ping", cmd_ping))
  ptb_app.add_handler(CallbackQueryHandler(on_callback))
  ptb_app.add_handler(
      MessageHandler(filters.ChatType.CHANNEL, on_channel_post)
  )
  ptb_app.add_handler(
      MessageHandler(
          filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
          on_text_message,
      )
  )

  worker_task = asyncio.create_task(queue_worker(ptb_app.bot))
  logging.info(f"Bot starting via Telegram Bot API. FFmpeg available: {HAS_FFMPEG}")

  await ptb_app.initialize()
  await ptb_app.bot.delete_webhook(drop_pending_updates=False)
  await ptb_app.start()
  await ptb_app.updater.start_polling(
      drop_pending_updates=False,
      poll_interval=0.5,
      timeout=20,
  )

  try:
    await asyncio.Event().wait()
  finally:
    worker_task.cancel()
    if ptb_app.updater and ptb_app.updater.running:
      await ptb_app.updater.stop()
    if ptb_app.running:
      await ptb_app.stop()
    await ptb_app.shutdown()
    server.close()
    await server.wait_closed()
    cleanup_all_temps()


if __name__ == "__main__":
  asyncio.run(run_all())
