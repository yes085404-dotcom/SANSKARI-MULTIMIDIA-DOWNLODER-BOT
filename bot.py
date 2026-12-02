import asyncio
import json
import os
import re
import secrets
import shutil
import tempfile
import time
from urllib.parse import urlparse
import aiohttp
from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
import yt_dlp

# --- Config ---
API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "8283878643"))
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").lstrip("@")
STORAGE_CHANNEL_ENV = os.environ.get("STORAGE_CHANNEL_ID", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
STATE_FILE = os.path.join(tempfile.gettempdir(), "bot_runtime_state.json")
HAS_FFMPEG = shutil.which("ffmpeg") is not None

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

app = Client(
    "media_downloader_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workers=4,
    in_memory=True,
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
active_task: asyncio.Task | None = None
cancel_current = False
temp_dirs: set[str] = set()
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
  name = (
      f"{u.first_name or ''} {u.last_name or ''}".strip() or f"User_{u.id}"
  )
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


async def safe_edit(msg: Message | None, text: str, markup=None) -> None:
  if not msg:
    return
  try:
    await msg.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
  except FloodWait as e:
    await asyncio.sleep(e.value + 1)
  except Exception:
    pass


async def safe_delete(msg: Message | None) -> None:
  if not msg:
    return
  try:
    await msg.delete()
  except Exception:
    pass


async def get_bot_username(client: Client) -> str:
  global BOT_USERNAME
  if BOT_USERNAME:
    return BOT_USERNAME
  me = await client.get_me()
  BOT_USERNAME = (me.username or "").lstrip("@")
  return BOT_USERNAME


async def download_with_aiohttp(
    url: str, out_dir: str, progress_msg: Message, label: str
) -> str | None:
  headers = {
      "User-Agent": (
          "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
      )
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

            await safe_edit(
                progress_msg,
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


def _run_yt_dlp(
    url: str, out_dir: str, mode: str = "mp4", quality: str = "best"
) -> str | None:
  if mode == "mp3":
    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "%(title).80s.%(ext)s"),
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }
    if HAS_FFMPEG:
      ydl_opts["postprocessors"] = [{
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
    ydl_opts = {
        "outtmpl": os.path.join(out_dir, "%(title).80s.%(ext)s"),
        "format": fmt_str,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        },
    }

  with yt_dlp.YoutubeDL(ydl_opts) as ydl:
    info = ydl.extract_info(url, download=True)
    if not info:
      return None
    prepared = ydl.prepare_filename(info)
    if mode == "mp3":
      mp3_cand = os.path.splitext(prepared)[0] + ".mp3"
      if os.path.exists(mp3_cand):
        return mp3_cand
    mp4_cand = os.path.splitext(prepared)[0] + ".mp4"
    if mode == "mp4" and os.path.exists(mp4_cand):
      return mp4_cand
    if os.path.exists(prepared):
      return prepared
    for f in os.listdir(out_dir):
      p = os.path.join(out_dir, f)
      if os.path.isfile(p) and not p.endswith(".part"):
        return p
  return None


async def resolve_and_download(
    job: dict, out_dir: str, progress_msg: Message
) -> str | None:
  url = job["url"]
  mode = job.get("mode", "mp4")
  quality = job.get("quality", "best")

  if mode == "auto" and not is_social_url(url):
    direct_path = await download_with_aiohttp(
        url, out_dir, progress_msg, "Downloading..."
    )
    if direct_path:
      return direct_path

  if cancel_current:
    raise asyncio.CancelledError("Cancelled")

  await safe_edit(
      progress_msg,
      "Resolving stream / downloading...",
      main_keyboard(),
  )
  loop = asyncio.get_running_loop()
  effective_mode = "mp3" if mode == "mp3" else "mp4"
  effective_quality = quality if mode == "mp4" else "best"
  yt_path = await loop.run_in_executor(
      None, _run_yt_dlp, url, out_dir, effective_mode, effective_quality
  )
  if yt_path and os.path.exists(yt_path):
    return yt_path

  if mode == "mp4":
    return await download_with_aiohttp(
        url, out_dir, progress_msg, "Downloading..."
    )
  return None


async def upload_progress_cb(
    current: int, total: int, progress_msg: Message, start_t: float, state_d: dict
) -> None:
  if cancel_current:
    raise asyncio.CancelledError("Cancelled")
  now = time.time()
  if now - state_d["last_t"] < 1.5 and current < total:
    return
  state_d["last_t"] = now
  elapsed = max(now - start_t, 0.1)
  speed = current / elapsed
  pct = (current / total * 100.0) if total > 0 else 0.0
  eta = format_eta((total - current) / max(speed, 1.0)) if total > 0 else "..."
  await safe_edit(
      progress_msg,
      f"Uploading...\n"
      f"Progress: {pct:.1f}%\n"
      f"Size: {human_size(current)} / {human_size(total)}\n"
      f"Speed: {human_size(speed)}/s | ETA: {eta}",
      main_keyboard(),
  )


async def handle_job(job: dict) -> None:
  global cancel_current
  cancel_current = False
  url = job["url"]
  target_chat_id = job["chat_id"]
  stats["current_url"] = url

  status_msg = await app.send_message(
      target_chat_id,
      f"Processing...\n{url}",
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
          await safe_edit(
              status_msg,
              f"Retrying ({attempt}/2)...",
              main_keyboard(),
          )
        file_path = await resolve_and_download(job, work_dir, status_msg)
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
      await safe_edit(
          status_msg,
          f"Could not download from link.{err_txt}",
          main_keyboard(),
      )
      stats["failed"] += 1
      return

    start_up = time.time()
    up_state = {"last_t": 0.0}
    clean_name = os.path.basename(file_path)
    low = file_path.lower()

    if low.endswith(".mp3") or (
        job.get("mode") == "mp3"
        and low.endswith((".mp3", ".m4a", ".ogg", ".opus", ".wav"))
    ):
      await app.send_audio(
          chat_id=target_chat_id,
          audio=file_path,
          caption=clean_name,
          progress=upload_progress_cb,
          progress_args=(status_msg, start_up, up_state),
      )
    elif low.endswith((".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v")):
      await app.send_video(
          chat_id=target_chat_id,
          video=file_path,
          caption=clean_name,
          supports_streaming=True,
          progress=upload_progress_cb,
          progress_args=(status_msg, start_up, up_state),
      )
    else:
      await app.send_document(
          chat_id=target_chat_id,
          document=file_path,
          caption=clean_name,
          progress=upload_progress_cb,
          progress_args=(status_msg, start_up, up_state),
      )

    stats["completed"] += 1
    await safe_edit(
        status_msg,
        "Done. Send next link anytime.",
        main_keyboard(),
    )

  except asyncio.CancelledError:
    stats["failed"] += 1
    await safe_edit(
        status_msg,
        "Cancelled and temp files deleted.",
        main_keyboard(),
    )
  except Exception as e:
    stats["failed"] += 1
    await safe_edit(
        status_msg,
        f"Error: {e}",
        main_keyboard(),
    )
  finally:
    cleanup_path(file_path)
    cleanup_path(work_dir)
    stats["current_url"] = None


async def queue_worker() -> None:
  while True:
    job = await link_queue.get()
    try:
      await handle_job(job)
    finally:
      link_queue.task_done()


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
  print(f"HTTP health server listening on 0.0.0.0:{PORT}", flush=True)
  return server


async def build_status_text() -> str:
  disk = shutil.disk_usage(tempfile.gettempdir())
  free_txt = human_size(disk.free)
  total_txt = human_size(disk.total)
  cur = stats["current_url"] or "None"
  ch = state.get("storage_channel") or "Not Set"
  ff_txt = "Ready" if HAS_FFMPEG else "Missing"
  return (
      f"Status\n"
      f"Queue: {link_queue.qsize()} | Active: {cur}\n"
      f"Completed: {stats['completed']} | Failed: {stats['failed']}\n"
      f"FFmpeg (MP3/HD): {ff_txt}\n"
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
    client: Client, chat_id: int, user_id: int, code: str
) -> bool:
  short_entry = state["short_links"].get(code)
  if short_entry:
    if short_entry.get("used"):
      await client.send_message(
          chat_id, "यह one-time लिंक पहले ही इस्तेमाल हो चुका है।"
      )
      return True
    short_entry["used"] = True
    short_entry["used_by"] = user_id
    save_state()
    target_code = short_entry["target_code"]
    saved = state["saved_items"].get(target_code)
    if not saved:
      await client.send_message(chat_id, "सेव किया गया वीडियो नहीं मिला।")
      return True
    try:
      await client.copy_message(
          chat_id=chat_id,
          from_chat_id=saved["chat_id"],
          message_id=saved["message_id"],
      )
    except Exception as e:
      await client.send_message(chat_id, f"वीडियो भेजने में त्रुटि: {e}")
    return True

  saved = state["saved_items"].get(code)
  if not saved:
    return False

  if saved.get("mode") == "single":
    if saved.get("used"):
      await client.send_message(
          chat_id, "यह लिंक केवल एक व्यक्ति के लिए था और इस्तेमाल हो चुका है।"
      )
      return True
    saved["used"] = True
    saved["used_by"] = user_id
    save_state()

  try:
    await client.copy_message(
        chat_id=chat_id,
        from_chat_id=saved["chat_id"],
        message_id=saved["message_id"],
    )
  except Exception as e:
    await client.send_message(chat_id, f"वीडियो भेजने में त्रुटि: {e}")
  return True


@app.on_message(filters.command("start") & filters.private)
async def cmd_start(client: Client, message: Message) -> None:
  user = message.from_user
  if not user:
    return
  uid = user.id
  parts = message.text.split(maxsplit=1)
  payload = parts[1].strip() if len(parts) > 1 else ""

  if payload.startswith("adm_"):
    inv = state["admin_invites"].get(payload)
    if not inv or inv.get("revoked"):
      await message.reply_text("यह Admin लिंक अमान्य या रद्द कर दिया गया है।")
      return
    if inv.get("used"):
      await message.reply_text("यह Admin लिंक पहले ही इस्तेमाल हो चुका है।")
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
    await message.reply_text(
        "आपको Mr.Sanskari ने Admin बनाया है।",
        reply_markup=main_keyboard(),
    )
    return

  if payload:
    handled = await deliver_saved_code(client, message.chat.id, uid, payload)
    if handled:
      return

  if not is_admin_or_owner(uid):
    return

  await message.reply_text(
      "यहाँ कोई भी सपोर्टेड लिंक भेजें।\n\n"
      "लिंक भेजते ही प्रोसेस शुरू होगा, वीडियो/ऑडियो सीधे आपको मिल जाएगा, "
      "और सर्वर की अस्थायी फ़ाइल तुरंत डिलीट हो जाएगी। उसके बाद आप अगला लिंक भेज सकते हैं।",
      reply_markup=main_keyboard(),
  )


@app.on_message(filters.command("save") & filters.private)
async def cmd_save(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  reply = message.reply_to_message
  if not reply or not (
      reply.video or reply.document or reply.animation or reply.audio
  ):
    await message.reply_text(
        "कृपया किसी वीडियो/मीडिया मैसेज के reply में /save भेजें।"
    )
    return

  token = secrets.token_hex(5)
  pending_save_mode[token] = {
      "owner_chat_id": message.chat.id,
      "source_chat_id": reply.chat.id,
      "source_msg_id": reply.id,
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
  await message.reply_text(
      "इस सेव लिंक का प्रकार चुनें:",
      reply_markup=kb,
  )


@app.on_message(filters.command("short") & filters.private)
async def cmd_short(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  pending_short_wait.add(message.from_user.id)
  await message.reply_text("कृपया वह लिंक भेजें")


@app.on_message(filters.command("addadmin") & filters.private)
async def cmd_addadmin(client: Client, message: Message) -> None:
  if not message.from_user or not is_owner(message.from_user.id):
    return
  token = "adm_" + secrets.token_urlsafe(8)
  state["admin_invites"][token] = {
      "created_at": time.time(),
      "used": False,
      "used_by": None,
      "revoked": False,
  }
  save_state()
  b_user = await get_bot_username(client)
  link = (
      f"https://t.me/{b_user}?start={token}"
      if b_user
      else f"/start {token}"
  )
  await message.reply_text(
      f"Unique Single-Use Admin Link (1 Link = 1 Person):\n{link}"
  )


@app.on_message(filters.command("revokeadmin") & filters.private)
async def cmd_revokeadmin(_: Client, message: Message) -> None:
  if not message.from_user or not is_owner(message.from_user.id):
    return
  invites = state["admin_invites"]
  if not invites:
    await message.reply_text("कोई invite link मौजूद नहीं है।")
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
        InlineKeyboardButton(
            f"#{idx} ({tok[:10]}...)", callback_data=f"inv_info_{tok}"
        )
    ])
    buttons.append([
        InlineKeyboardButton(status_lbl, callback_data=f"inv_st_{tok}")
    ])
    if status_lbl == "unused":
      buttons.append([
          InlineKeyboardButton("revoke", callback_data=f"inv_rev_{tok}")
      ])
    idx += 1

  await message.reply_text(
      "Admin Invite Links:",
      reply_markup=InlineKeyboardMarkup(buttons),
  )


@app.on_message(filters.command("removeadmin") & filters.private)
async def cmd_removeadmin(_: Client, message: Message) -> None:
  if not message.from_user or not is_owner(message.from_user.id):
    return
  admins = state["admins"]
  if not admins:
    await message.reply_text("कोई admin मौजूद नहीं है।")
    return

  buttons = []
  for uid_str, adm in admins.items():
    label = f"{adm.get('name')} ({adm.get('username')}) — {adm.get('id')}"
    buttons.append([
        InlineKeyboardButton(label, callback_data=f"rmadm_pick_{uid_str}")
    ])

  await message.reply_text(
      "हटाने के लिए Admin चुनें:",
      reply_markup=InlineKeyboardMarkup(buttons),
  )


@app.on_message(filters.command("admins") & filters.private)
async def cmd_admins(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  admins = state["admins"]
  if not admins:
    await message.reply_text("अभी कोई admin नहीं जुड़ा है।")
    return
  lines = [
      f"• {a.get('name')} ({a.get('username')}) — {a.get('id')}"
      for a in admins.values()
  ]
  await message.reply_text("Admins:\n" + "\n".join(lines))


@app.on_message(filters.command("hosts") & filters.private)
async def cmd_hosts(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  lines = "\n".join(f"- {h}" for h in SUPPORTED_HOSTS)
  await message.reply_text(
      f"Supported Hosts:\n{lines}", reply_markup=main_keyboard()
  )


@app.on_message(filters.command("status") & filters.private)
async def cmd_status(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  await message.reply_text(
      await build_status_text(), reply_markup=main_keyboard()
  )


@app.on_message(filters.command("clean") & filters.private)
async def cmd_clean(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  removed = cleanup_all_temps()
  await message.reply_text(
      f"Cleaned {removed} temporary item(s).", reply_markup=main_keyboard()
  )


@app.on_message(filters.command("ping") & filters.private)
async def cmd_ping(_: Client, message: Message) -> None:
  if not message.from_user or not is_admin_or_owner(message.from_user.id):
    return
  t0 = time.time()
  m = await message.reply_text("Pinging...")
  ms = int((time.time() - t0) * 1000)
  await m.edit_text(f"Pong: {ms} ms", reply_markup=main_keyboard())


@app.on_callback_query()
async def on_callback(client: Client, query: CallbackQuery) -> None:
  global cancel_current
  user = query.from_user
  uid = user.id if user else None
  if not is_admin_or_owner(uid):
    await query.answer("Authorized नहीं है।", show_alert=True)
    return

  data = query.data or ""

  if data == "act_status":
    await query.answer()
    await safe_edit(query.message, await build_status_text(), main_keyboard())
    return
  if data == "act_clean":
    removed = cleanup_all_temps()
    await query.answer(f"Cleaned {removed}", show_alert=False)
    await safe_edit(
        query.message,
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
    await safe_delete(query.message)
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
      await safe_delete(query.message)
      await query.answer()
      return
    await query.answer()
    await safe_edit(
        query.message,
        "MP4 Quality चुनें:",
        quality_keyboard(tok),
    )
    return

  if data.startswith("fmt_back_"):
    tok = data[len("fmt_back_") :]
    if tok not in pending_format_choice:
      await safe_delete(query.message)
      await query.answer()
      return
    await query.answer()
    await safe_edit(
        query.message,
        "Format चुनें:",
        format_choice_keyboard(tok),
    )
    return

  if data.startswith("fmt_cancel_"):
    tok = data[len("fmt_cancel_") :]
    pending_format_choice.pop(tok, None)
    await safe_delete(query.message)
    await query.answer("Cancelled")
    return

  if data.startswith("qual_"):
    rest = data[len("qual_") :]
    q_code, tok = rest.split("_", 1)
    entry = pending_format_choice.pop(tok, None)
    await safe_delete(query.message)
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
    await safe_delete(query.message)
    if not pend:
      await query.answer()
      return

    storage_ch = state.get("storage_channel")
    if not storage_ch:
      await client.send_message(
          pend["owner_chat_id"],
          "Storage Channel सेट नहीं है। Bot को अपने private channel में Admin बनाएं और channel में एक मैसेज डालें (या STORAGE_CHANNEL_ID भरें)।",
      )
      await query.answer()
      return

    try:
      copied = await client.copy_message(
          chat_id=storage_ch,
          from_chat_id=pend["source_chat_id"],
          message_id=pend["source_msg_id"],
      )
      code = secrets.token_urlsafe(6)
      state["saved_items"][code] = {
          "chat_id": storage_ch,
          "message_id": copied.id,
          "mode": "single" if is_single else "unlimited",
          "used": False,
          "used_by": None,
      }
      save_state()
      b_user = await get_bot_username(client)
      link = (
          f"https://t.me/{b_user}?start={code}"
          if b_user
          else f"/start {code}"
      )
      mode_txt = "1 Link = 1 Person" if is_single else "Unlimited"
      await client.send_message(
          pend["owner_chat_id"],
          f"Saved ({mode_txt}):\n{link}",
      )
    except Exception as e:
      await client.send_message(
          pend["owner_chat_id"], f"Save करने में त्रुटि: {e}"
      )
    await query.answer()
    return

  if data.startswith("savemode_cancel_"):
    tok = data[len("savemode_cancel_") :]
    pending_save_mode.pop(tok, None)
    await safe_delete(query.message)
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
      await safe_edit(query.message, "Invite link बंद कर दिया गया है।")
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
    await safe_edit(
        query.message,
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
    await safe_edit(query.message, msg_txt)
    await query.answer()
    await asyncio.sleep(2)
    await safe_delete(query.message)
    return

  if data.startswith("rmadm_no_") or data == "rmadm_cancel":
    await safe_delete(query.message)
    await query.answer("Cancelled")
    return


@app.on_message(filters.channel)
async def on_channel_post(_: Client, message: Message) -> None:
  if state.get("storage_channel") is None and message.chat:
    state["storage_channel"] = message.chat.id
    save_state()


@app.on_message(filters.private & filters.text & ~filters.command([]))
async def on_text_message(client: Client, message: Message) -> None:
  if not message.from_user:
    return
  uid = message.from_user.id
  if not is_admin_or_owner(uid):
    return

  txt = (message.text or "").strip()

  if uid in pending_short_wait:
    pending_short_wait.discard(uid)
    code = extract_code_from_arg(txt)
    if not code or code not in state["saved_items"]:
      await message.reply_text(
          "कृपया इस bot द्वारा बनाया गया वैध वीडियो लिंक भेजें।"
      )
      return
    short_tok = "sh_" + secrets.token_urlsafe(7)
    state["short_links"][short_tok] = {
        "target_code": code,
        "used": False,
        "used_by": None,
    }
    save_state()
    b_user = await get_bot_username(client)
    one_time_url = (
        f"https://t.me/{b_user}?start={short_tok}"
        if b_user
        else f"/start {short_tok}"
    )
    await message.reply_text(f"One-Time Use Link:\n{one_time_url}")
    return

  urls = extract_urls(txt)
  if not urls:
    return

  for u in urls:
    if is_social_url(u):
      tok = secrets.token_hex(6)
      pending_format_choice[tok] = {
          "url": u,
          "chat_id": message.chat.id,
      }
      await message.reply_text(
          "Format चुनें:",
          reply_markup=format_choice_keyboard(tok),
      )
    else:
      await link_queue.put({
          "url": u,
          "chat_id": message.chat.id,
          "mode": "auto",
          "quality": "best",
      })
      if link_queue.qsize() > 1:
        await message.reply_text(
            f"Added to queue (Position: {link_queue.qsize()}).",
            reply_markup=main_keyboard(),
        )


async def run_bot() -> None:
  global active_task
  cleanup_all_temps()
  server = await start_http_health_server()
  print("Starting Pyrogram client...", flush=True)
  try:
    await app.start()
    me = await app.get_me()
    print(f"Pyrogram started as @{me.username} ({me.id})", flush=True)
  except Exception as e:
    print(f"FATAL app.start error: {e}", flush=True)
    server.close()
    await server.wait_closed()
    return
  active_task = asyncio.create_task(queue_worker())
  print(f"Bot started. FFmpeg available: {HAS_FFMPEG}", flush=True)
  try:
    await asyncio.Event().wait()
  finally:
    if active_task:
      active_task.cancel()
    server.close()
    await server.wait_closed()
    cleanup_all_temps()
    await app.stop()


if __name__ == "__main__":
  loop = asyncio.new_event_loop()
  asyncio.set_event_loop(loop)
  loop.run_until_complete(run_bot())
