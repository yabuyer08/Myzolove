import os
import re
import csv
import asyncio
import logging
import sqlite3
import tempfile
import subprocess
import shlex
from io import StringIO, BytesIO
from pathlib import Path
from datetime import datetime, timedelta
from telegram.constants import MessageEntityType

from dotenv import load_dotenv
from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters
import yt_dlp

# ----------------------- ЛОГИ -----------------------
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("yt_audio_bot")

# ----------------------- ENV -----------------------
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}

# ----------------------- БАЗА (SQLite) -----------------------
DB_PATH = "subscribers.db"

def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS users (
        chat_id       INTEGER PRIMARY KEY,
        username      TEXT,
        first_name    TEXT,
        last_name     TEXT,
        is_active     INTEGER DEFAULT 1,
        status_reason TEXT,
        created_at    TEXT,
        last_seen     TEXT
    )""")
    return conn

def _migrate_db():
    conn = _db()
    try:
        conn.execute("ALTER TABLE users ADD COLUMN status_reason TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    conn.close()

def add_or_update_user(u) -> None:
    conn = _db()
    now = datetime.utcnow().isoformat()
    conn.execute("""
        INSERT INTO users (chat_id, username, first_name, last_name, is_active, created_at, last_seen)
        VALUES (?, ?, ?, ?, 1, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            username=excluded.username,
            first_name=excluded.first_name,
            last_name=excluded.last_name,
            is_active=1,
            status_reason=NULL,
            last_seen=excluded.last_seen
    """, (u.id, u.username, u.first_name, u.last_name, now, now))
    conn.commit()
    conn.close()

def set_active(chat_id: int, active: bool, reason: str | None = None) -> None:
    conn = _db()
    conn.execute(
        "UPDATE users SET is_active=?, status_reason=?, last_seen=? WHERE chat_id=?",
        (1 if active else 0, None if active else (reason or "unknown"),
         datetime.utcnow().isoformat(), chat_id),
    )
    conn.commit()
    conn.close()

def get_active_chat_ids() -> list[int]:
    conn = _db()
    ids = [row[0] for row in conn.execute("SELECT chat_id FROM users WHERE is_active=1")]
    conn.close()
    return ids

def _count(query: str, params: tuple = ()) -> int:
    conn = _db()
    cur = conn.execute(query, params)
    val = cur.fetchone()[0]
    conn.close()
    return int(val or 0)

def get_stats() -> dict:
    now = datetime.utcnow()
    day_ago = (now - timedelta(days=1)).isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()
    return {
        "total":        _count("SELECT COUNT(*) FROM users"),
        "active":       _count("SELECT COUNT(*) FROM users WHERE is_active=1"),
        "inactive":     _count("SELECT COUNT(*) FROM users WHERE is_active=0"),
        "blocked":      _count("SELECT COUNT(*) FROM users WHERE is_active=0 AND status_reason='blocked'"),
        "new_24h":      _count("SELECT COUNT(*) FROM users WHERE created_at>=?", (day_ago,)),
        "active_24h":   _count("SELECT COUNT(*) FROM users WHERE last_seen>=?", (day_ago,)),
        "new_7d":       _count("SELECT COUNT(*) FROM users WHERE created_at>=?", (week_ago,)),
        "active_7d":    _count("SELECT COUNT(*) FROM users WHERE last_seen>=?", (week_ago,)),
    }

# ----------------------- YouTube / АУДІО -----------------------
YOUTUBE_RE = re.compile(r"(https?://)?(www\.)?(youtube\.com|youtu\.be)/\S+")

def _download_best_audio(url: str, out_dir: Path, to_mp3: bool = True) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(out_dir / "%(id)s.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
    }
    if to_mp3:
        ydl_opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        downloaded = Path(ydl.prepare_filename(info))
    return downloaded.with_suffix(".mp3") if to_mp3 else downloaded

def _convert_to_ogg_opus(src_audio: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    ogg_path = out_dir / (src_audio.stem + ".ogg")
    cmd = f'ffmpeg -y -i "{src_audio}" -vn -ac 1 -ar 48000 -c:a libopus -b:a 64k "{ogg_path}"'
    subprocess.run(shlex.split(cmd), check=True)
    return ogg_path

def _extract_youtube_url(text: str) -> str | None:
    m = YOUTUBE_RE.search(text or "")
    return m.group(0) if m else None

# ----------------------- ІНЛАЙН-КНОПКИ -----------------------
def _build_inline_kb(spec: str) -> InlineKeyboardMarkup | None:
    """
    spec:
      - ряди кнопок: ';;'
      - кнопки в рядку: '||'
      - кнопка: 'Текст|https://link'
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    rows = []
    for row in spec.split(";;"):
        row = row.strip()
        if not row:
            continue
        btns = []
        for chunk in row.split("||"):
            chunk = chunk.strip()
            if not chunk or "|" not in chunk:
                continue
            text, url = chunk.split("|", 1)
            text, url = text.strip(), url.strip()
            if text and url:
                btns.append(InlineKeyboardButton(text=text, url=url))
        if btns:
            rows.append(btns)
    return InlineKeyboardMarkup(rows) if rows else None

# ----------------------- ДОПОМОЖНІ: ВИБІР МЕДІА -----------------------
MEDIA_URL_RE = re.compile(r'(https?://\S+\.(?:jpg|jpeg|png|mp4|gif))', re.IGNORECASE)

def _extract_media_url_from_text(text: str) -> tuple[str | None, str]:
    """Знаходимо перший URL на .jpg/.jpeg/.png/.mp4/.gif і прибираємо його з тексту."""
    if not text:
        return None, text
    m = MEDIA_URL_RE.search(text)
    if not m:
        return None, text
    url = m.group(1)
    new_text = (text[:m.start()] + text[m.end():]).strip()
    return url, new_text

def _pick_media_source(update: Update, fallback_text: str):
    """
    Повертає (media_type, media_source, caption_text).
      media_type: 'photo' | 'video' | 'animation' | None
      media_source: file_id або http(s) URL
      caption_text: текст підпису
    Пріоритет: у самому повідомленні → у reply → URL у тексті.
    """
    msg = update.message
    caption_text = fallback_text

    # у самому повідомленні
    if msg.photo:
        return "photo", msg.photo[-1].file_id, caption_text
    if msg.video:
        return "video", msg.video.file_id, caption_text
    if msg.animation:
        return "animation", msg.animation.file_id, caption_text
    if msg.document and (msg.document.mime_type == "image/gif" or (msg.document.file_name or "").lower().endswith(".gif")):
        return "animation", msg.document.file_id, caption_text

    # у reply
    r = msg.reply_to_message
    if r:
        if r.photo:
            return "photo", r.photo[-1].file_id, caption_text
        if r.video:
            return "video", r.video.file_id, caption_text
        if r.animation:
            return "animation", r.animation.file_id, caption_text
        if r.document and (r.document.mime_type == "image/gif" or (r.document.file_name or "").lower().endswith(".gif")):
            return "animation", r.document.file_id, caption_text

    # URL у тексті
    url, cleaned = _extract_media_url_from_text(caption_text)
    if url:
        ext = url.lower().rsplit(".", 1)[-1]
        if ext in {"jpg", "jpeg", "png"}:
            return "photo", url, cleaned
        if ext == "mp4":
            return "video", url, cleaned
        if ext == "gif":
            return "animation", url, cleaned

    return None, None, caption_text

# ----------------------- ОСНОВНІ ХЕНДЛЕРИ -----------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    add_or_update_user(user)

    keyboard = [[KeyboardButton("Музику"), KeyboardButton("Аудіо з відео")]]
    markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True)
    await update.message.reply_text(
        "Привіт! Обери в меню, що саме ти хочеш завантажити?\n\n"
        "Натиснувши /stop ти відпишешся від сповіщень.",
        reply_markup=markup
    )

async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    set_active(update.effective_chat.id, False, reason="manual_unsub")
    await update.message.reply_text("Ти відписався від сповіщень. Повернутися можна командою /start.")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Надішли лінк на YouTube або обери пункт у меню.\n"
        "/start — показати меню (та підписатися)\n"
        "/stop — відписатися\n"
        "/stats — статистика (адмін)\n"
        "/export_users — CSV (адмін)\n"
        "/broadcast Текст… — розсилка тексту (адмін)\n"
        "/broadcast_rich Текст ||| Кнопки — розсилка з кнопками + (фото/відео/GIF)"
    )

async def pick_music(update: Update, context: ContextTypes.DEFAULT_TYPE):
    add_or_update_user(update.effective_user)
    context.user_data["mode"] = "music_mp3"
    await update.message.reply_text("Кидай посилання на YouTube — зроблю MP3 🎵")

async def pick_audio_from_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    add_or_update_user(update.effective_user)
    context.user_data["mode"] = "audio_mp3"
    await update.message.reply_text("Кидай посилання на YouTube — витягну аудіо у MP3 🎧")

async def _process_url(update: Update, context: ContextTypes.DEFAULT_TYPE, as_voice: bool):
    msg = update.message
    add_or_update_user(update.effective_user)

    url = _extract_youtube_url(msg.text or "")
    if not url:
        await msg.reply_text("Будь ласка, надішли посилання на YouTube.")
        return

    await msg.chat.send_action(ChatAction.RECORD_VOICE if as_voice else ChatAction.UPLOAD_DOCUMENT)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        try:
            mp3 = _download_best_audio(url, tmp, to_mp3=True)
            if as_voice:
                ogg = _convert_to_ogg_opus(mp3, tmp)
                await msg.reply_voice(voice=ogg.open("rb"))
            else:
                await msg.reply_audio(audio=mp3.open("rb"))
        except yt_dlp.utils.DownloadError as e:
            logger.exception("DownloadError")
            await msg.reply_text(f"Не вдалося завантажити аудіо: {e}")
        except FileNotFoundError:
            await msg.reply_text("Схоже, ffmpeg не встановлено або не в PATH. Встанови ffmpeg і спробуй знову.")
        except Exception as e:
            logger.exception("Unexpected error")
            await msg.reply_text(f"Сталася помилка: {e}")

async def any_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.user_data.get("mode")
    if mode in {"music_mp3", "audio_mp3"}:
        await _process_url(update, context, as_voice=False)
        return
    await _process_url(update, context, as_voice=False)

# ----------------------- РОЗСИЛКИ / СТАТИСТИКА / ЕКСПОРТ -----------------------
async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("Лише адміністратори можуть робити розсилку.")
        return
    if not context.args:
        await update.message.reply_text("Приклад: /broadcast Завтра оновлення бота 🌟")
        return

    text = " ".join(context.args).strip()
    chat_ids = get_active_chat_ids()
    await update.message.reply_text(f"Починаю розсилку по {len(chat_ids)} підписникам…")

    sem = asyncio.Semaphore(20)
    sent, failed, deactivated = 0, 0, 0

    async def _send_one(cid: int):
        nonlocal sent, failed, deactivated
        async with sem:
            try:
                await context.bot.send_message(cid, text, disable_web_page_preview=True)
                sent += 1
            except Exception as e:
                s = str(e).lower()
                if "bot was blocked" in s or "chat not found" in s:
                    set_active(cid, False, reason="blocked")
                    deactivated += 1
                else:
                    logger.warning("Broadcast to %s failed: %s", cid, e)
                failed += 1

    await asyncio.gather(*[_send_one(cid) for cid in chat_ids])
    await update.message.reply_text(
        f"Готово ✅\nУспішно: {sent}\nПомилок: {failed}\nДеактивовано: {deactivated}"
    )

async def broadcast_rich_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /broadcast_rich Текст ||| Кнопка1|https://..||Кнопка2|https://..
    Працює:
      • як підпис до медіа (photo/video/gif) — команда в caption,
      • у відповіді на медіа,
      • із URL .jpg/.png/.mp4/.gif у тексті.
    """
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("Лише адміністратори можуть робити розсилку.")
        return

    import re
    msg = update.message

    # Беремо сирий текст з message.text або message.caption
    raw = (msg.text or msg.caption or "").strip()

    # Акуратно зрізаємо саму команду (з optional @username) + будь-які пробіли/переноси після неї
    # ПРИКЛАДИ, які правильно розберуться:
    # "/broadcast_rich Текст ...", "/broadcast_rich\nТекст ...", "/broadcast_rich@MyBot   Текст ..."
    raw = re.sub(r"^/broadcast_rich(?:@\w+)?\s+", "", raw, flags=re.IGNORECASE)

    if not raw or "|||" not in raw:
        await update.message.reply_text(
            "Приклад:\n"
            "/broadcast_rich ❗️УВАГА❗️ 2300 грн — забрати ||| "
            "Приєднатись|https://t.me/join||Почати✅|https://site.com\n\n"
            "Можеш прикріпити фото/відео/GIF, відповісти на медіа, або вставити URL .jpg/.png/.mp4/.gif у текст."
        )
        return

    text_part, _, kb_part = raw.partition("|||")
    text_part = text_part.strip()
    kb = _build_inline_kb(kb_part)

    # Визначаємо медіа (в самому повідомленні, у reply, або URL у тексті)
    media_type, media_source, caption_text = _pick_media_source(update, text_part)

    chat_ids = get_active_chat_ids()
    await update.message.reply_text(
        f"Розсилка (rich) по {len(chat_ids)} підписникам…"
        + (f" [медіа: {media_type}]" if media_type else " [без медіа]")
    )

    sem = asyncio.Semaphore(12)
    sent, failed, deactivated = 0, 0, 0

    async def _send_one(cid: int):
        nonlocal sent, failed, deactivated
        async with sem:
            try:
                # 1-ша спроба — як є (file_id або URL)
                if media_type == "photo":
                    await context.bot.send_photo(cid, media_source, caption=caption_text, reply_markup=kb)
                elif media_type == "video":
                    await context.bot.send_video(cid, media_source, caption=caption_text, reply_markup=kb)
                elif media_type == "animation":
                    await context.bot.send_animation(cid, media_source, caption=caption_text, reply_markup=kb)
                else:
                    await context.bot.send_message(cid, caption_text, reply_markup=kb, disable_web_page_preview=True)
                sent += 1
                return

            except Exception as e1:
                s1 = str(e1).lower()

                # Заблокований/чат зник
                if "bot was blocked" in s1 or "chat not found" in s1:
                    set_active(cid, False, reason="blocked")
                    deactivated += 1
                    failed += 1
                    return

                # Фолбек: протухлий file_id → беремо свіжий file_path
                try:
                    if media_type in {"photo", "video", "animation"} and media_source and not str(media_source).startswith("http"):
                        tg_file = await context.bot.get_file(media_source)
                        fresh_source = tg_file.file_path
                        if media_type == "photo":
                            await context.bot.send_photo(cid, fresh_source, caption=caption_text, reply_markup=kb)
                        elif media_type == "video":
                            await context.bot.send_video(cid, fresh_source, caption=caption_text, reply_markup=kb)
                        elif media_type == "animation":
                            await context.bot.send_animation(cid, fresh_source, caption=caption_text, reply_markup=kb)
                        sent += 1
                        return
                    raise e1
                except Exception as e2:
                    logger.warning("Broadcast rich to %s failed: %s", cid, e2)
                    failed += 1
                    return

    await asyncio.gather(*[_send_one(cid) for cid in chat_ids])
    await update.message.reply_text(
        f"Готово ✅\nУспішно: {sent}\nПомилок: {failed}\nДеактивовано: {deactivated}"
    )

# ----------------------- СТАТИСТИКА / ЕКСПОРТ -----------------------
async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("Лише адміністратори можуть переглядати статистику.")
        return
    s = get_stats()
    text = (
        "📊 Статистика бота\n\n"
        f"👥 Всього: {s['total']}\n"
        f"✅ Активні: {s['active']}\n"
        f"🚫 Неактивні: {s['inactive']}\n"
        f"⛔️ Заблокували: {s['blocked']}\n\n"
        f"🆕 Нові 24h: {s['new_24h']}\n"
        f"🔥 Активні 24h: {s['active_24h']}\n"
        f"🗓 Нові 7д: {s['new_7d']}\n"
        f"⚡️ Активні 7д: {s['active_7d']}"
    )
    await update.message.reply_text(text)

async def export_users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("Лише адміністратори можуть експортувати базу.")
        return

    conn = _db()
    rows = conn.execute(
        "SELECT chat_id, username, first_name, last_name, is_active, status_reason, created_at, last_seen FROM users"
    ).fetchall()
    conn.close()

    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(["chat_id","username","first_name","last_name","is_active","status_reason","created_at","last_seen"])
    writer.writerows(rows)

    bio = BytesIO(buf.getvalue().encode("utf-8"))
    bio.name = f"subscribers_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.csv"
    await update.message.reply_document(document=bio, caption="Експорт підписників (CSV)")

# ----------------------- MAIN -----------------------
def main():
    if not BOT_TOKEN or BOT_TOKEN.strip() == "":
        raise RuntimeError("Будь ласка, додай BOT_TOKEN у файл .env")

    _db().close()
    _migrate_db()

    app = Application.builder().token(BOT_TOKEN).build()

    # Команди
    
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("broadcast_rich", broadcast_rich_cmd))
    app.add_handler(
    MessageHandler(
        filters.CaptionRegex(r"^/broadcast_rich(?:@\w+)?") |
        (filters.CaptionEntity(MessageEntityType.BOT_COMMAND) & filters.CaptionRegex(r"^/broadcast_rich")),
        broadcast_rich_cmd
    )
)
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("export_users", export_users_cmd))

    # Кнопки меню
    app.add_handler(MessageHandler(filters.Regex("^Музику$"), pick_music))
    app.add_handler(MessageHandler(filters.Regex("^Аудіо з відео$"), pick_audio_from_video))

    # Текст/лінки
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, any_text))

    logger.info("Bot started. Waiting for updates…")
    app.run_polling()

if __name__ == "__main__":
    main()