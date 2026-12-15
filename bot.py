import asyncio
import os
import random
import re
import shutil
import sqlite3
import time
import traceback
import uuid
from contextlib import closing

from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from mutagen.mp3 import MP3

# ======================================================================
#  SETTINGS - change these if needed
# ======================================================================
CHANNEL = "@bekhruzbeksss"        # users must subscribe to this channel
SUPPORT = "@bekhruzbek717"        # shown by /support
ADMIN_IDS = []                    # your Telegram number id, e.g. [123456789] (send /myid to the bot)
MAX_DOWNLOAD = 20 * 1024 * 1024   # Telegram bots can download files up to 20 MB
# ======================================================================

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Add it in Render Environment Variables.")

PORT = int(os.getenv("PORT", "10000"))

# Long timeout: uploading a track over a slow connection must not fail.
bot = Bot(TOKEN, session=AiohttpSession(timeout=300))
dp = Dispatcher(storage=MemoryStorage())

WORK = "work"
os.makedirs(WORK, exist_ok=True)


class Edit(StatesGroup):
    text = State()
    cover = State()
    trim = State()
    speed = State()


# text fields the user can change: callback -> (mutagen key, name shown to user)
FIELDS = {
    "t_title": ("title", "title"),
    "t_artist": ("artist", "artist name"),
    "t_album": ("album", "album name"),
    "t_year": ("date", "year"),
}

# audio effects: callback -> ffmpeg audio filter
RESAMPLE = "aresample=44100"
EFFECTS = {
    "fast": "atempo=1.25",
    "slow": "atempo=0.85",
    "8d": "apulsator=hz=0.2,aecho=0.8:0.88:60:0.4",
    "slowrev": f"{RESAMPLE},asetrate=44100*0.85,{RESAMPLE},aecho=0.8:0.9:1000|1800:0.3|0.25",
    "nightcore": f"{RESAMPLE},asetrate=44100*1.25,{RESAMPLE}",
    "bass": "bass=g=10:f=100,alimiter=limit=0.95",
    "loud": "volume=1.6,alimiter=limit=0.95",
    "quiet": "volume=0.6",
    "echo": "aecho=0.8:0.9:500:0.35",
    "radio": "highpass=f=300,lowpass=f=3400,volume=1.3",
    "karaoke": "aformat=channel_layouts=stereo,pan=stereo|c0=c0-c1|c1=c1-c0",
    "reverse": "areverse",
}

START_TEXT = (
    "👋 Hi, {name}! I'm Muxaska, a music editor bot.\n\n"
    "Send me an MP3 and I can:\n"
    "• change its title, artist, album, year and cover picture\n"
    "• make a voice message or a spinning record video circle\n"
    "• change speed, add 8D, bass boost, slowed + reverb, nightcore, echo and more\n"
    "• trim it, fade it in/out, show its info and waveform\n"
    "• undo your last change\n\n"
    "Just send me a track to begin.\n"
    "Commands: /help /support /about"
)

HELP_TEXT = (
    "How to use me:\n"
    "1. Send me an audio file (MP3, up to 20 MB).\n"
    "2. Tap a button under it to edit it. You can use several buttons one after another, "
    "and ↩️ Undo goes back a step.\n"
    "3. Tap “More effects” for speed, reverb, bass, karaoke and more.\n\n"
    "Commands:\n"
    "/start - start the bot\n"
    "/help - this message\n"
    "/support - contact the developer\n"
    "/about - about this bot\n"
    "/myid - show your Telegram ID\n"
    "/cancel - cancel the current action"
)

ABOUT_TEXT = (
    "🎵 Muxaska - a music editor bot.\n"
    "Edit tags and covers, change speed and sound, and turn tracks into voice messages "
    "or spinning record videos.\n\n"
    f"Developer: {SUPPORT}\nChannel: {CHANNEL}"
)

CHECK_FAILED_TEXT = (
    f"I can't check your subscription to {CHANNEL} right now. "
    f"Please try again in a minute, or contact {SUPPORT}."
)
SUB_TEXT = (
    f"To use this bot, please subscribe to our channel {CHANNEL}.\n\n"
    "1. Tap “📢 My channel” and press Subscribe / Join inside the channel.\n"
    "2. Come back here and tap “✅ Check”."
)


# ---------- database (users and statistics) ----------

DB_FILE = "bot.db"


def db(sql, args=(), fetch=False):
    with closing(sqlite3.connect(DB_FILE)) as conn:
        cur = conn.execute(sql, args)
        rows = cur.fetchall() if fetch else None
        conn.commit()
        return rows


def db_init():
    db("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT, username TEXT, joined REAL)")
    db("CREATE TABLE IF NOT EXISTS stats (key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0)")


def db_add_user(user):
    db(
        "INSERT OR IGNORE INTO users (id, name, username, joined) VALUES (?, ?, ?, ?)",
        (user.id, user.full_name, user.username, time.time()),
    )


def db_bump(key):
    db(
        "INSERT INTO stats (key, value) VALUES (?, 1) "
        "ON CONFLICT(key) DO UPDATE SET value = value + 1",
        (key,),
    )


def db_stat(key):
    rows = db("SELECT value FROM stats WHERE key = ?", (key,), fetch=True)
    return rows[0][0] if rows else 0


db_init()


def is_admin(user_id):
    return user_id in ADMIN_IDS


# ---------- middlewares: user tracking and required channel subscription ----------

KNOWN_USERS = set()


class TrackUsersMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and not user.is_bot and user.id not in KNOWN_USERS:
            try:
                await asyncio.to_thread(db_add_user, user)
                KNOWN_USERS.add(user.id)
            except Exception as e:
                print(f"Could not save user: {e}")
        return await handler(event, data)


def sub_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 My channel", url=f"https://t.me/{CHANNEL.lstrip('@')}")],
        [InlineKeyboardButton(text="✅ Check", callback_data="check_sub")],
    ])


SUB_CACHE = {}          # user_id -> time of the last confirmed subscription
SUB_CACHE_SECONDS = 300 # do not ask Telegram again for 5 minutes


async def subscription_status(user_id):
    if time.time() - SUB_CACHE.get(user_id, 0) < SUB_CACHE_SECONDS:
        return "yes", "cached"
    try:
        member = await bot.get_chat_member(CHANNEL, user_id)
    except Exception as e:
        print(f"[subscription] user {user_id}: CHECK FAILED ({e}). Make the bot an ADMIN of {CHANNEL}.")
        return "error", str(e)
    raw = member.status
    if raw in ("creator", "administrator", "member"):
        state = "yes"
    elif raw == "restricted" and getattr(member, "is_member", False):
        state = "yes"
    else:
        state = "no"
    print(f"[subscription] user {user_id}: Telegram status '{raw}' -> {state}")
    if state == "yes":
        SUB_CACHE[user_id] = time.time()
    return state, raw


OPEN_COMMANDS = {"/start", "/help", "/support", "/about", "/myid", "/stats", "/broadcast"}


class SubscriptionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None or user.is_bot:
            return await handler(event, data)

        if isinstance(event, Message):
            text = event.text or ""
            cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
            if cmd in OPEN_COMMANDS:
                return await handler(event, data)
        elif isinstance(event, CallbackQuery):
            if event.data == "check_sub":
                return await handler(event, data)
        else:
            return await handler(event, data)

        status, _raw = await subscription_status(user.id)
        if status == "yes":
            return await handler(event, data)

        text = SUB_TEXT if status == "no" else CHECK_FAILED_TEXT
        kb = sub_keyboard() if status == "no" else None
        if isinstance(event, CallbackQuery):
            await event.answer(
                "Please subscribe to the channel first." if status == "no"
                else "Cannot check the subscription right now.",
                show_alert=True,
            )
            if event.message:
                await event.message.answer(text, reply_markup=kb)
        else:
            await event.answer(text, reply_markup=kb)
        return None


dp.message.outer_middleware(TrackUsersMiddleware())
dp.message.outer_middleware(SubscriptionMiddleware())
dp.callback_query.outer_middleware(TrackUsersMiddleware())
dp.callback_query.outer_middleware(SubscriptionMiddleware())


# ---------- helpers ----------

def newpath(ext):
    return os.path.join(WORK, uuid.uuid4().hex + ext)


def cleanup(max_age=3 * 3600):
    now = time.time()
    for name in os.listdir(WORK):
        p = os.path.join(WORK, name)
        try:
            if now - os.path.getmtime(p) > max_age:
                os.remove(p)
        except OSError:
            pass


async def ffmpeg(*args):
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loglevel", "error", *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError("FFmpeg is not installed or not in PATH")
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-300:])


def read_tags(path):
    try:
        t = EasyID3(path)
        return t.get("title", [None])[0], t.get("artist", [None])[0]
    except Exception:
        return None, None


def set_tag(path, key, value):
    try:
        tags = EasyID3(path)
    except ID3NoHeaderError:
        f = MP3(path)
        f.add_tags()
        f.save()
        tags = EasyID3(path)
    tags[key] = value
    tags.save(path)


def set_cover(path, img_path):
    try:
        id3 = ID3(path)
    except ID3NoHeaderError:
        id3 = ID3()
    id3.delall("APIC")
    with open(img_path, "rb") as f:
        id3.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=f.read()))
    id3.save(path)


def extract_cover(path, out):
    try:
        for frame in ID3(path).getall("APIC"):
            with open(out, "wb") as f:
                f.write(frame.data)
            return True
    except Exception:
        pass
    return False


def copy_tags(old, new):
    try:
        ID3(old).save(new)
    except Exception:
        pass


def duration_of(path):
    try:
        return float(MP3(path).info.length)
    except Exception:
        return 0.0


def fmt_time(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def info_text(path):
    info = MP3(path).info
    try:
        t = EasyID3(path)
        get = lambda k: (t.get(k) or ["-"])[0]
    except Exception:
        get = lambda k: "-"
    size = os.path.getsize(path) / (1024 * 1024)
    return (
        "ℹ️ Track info\n"
        f"Title: {get('title')}\n"
        f"Artist: {get('artist')}\n"
        f"Album: {get('album')}\n"
        f"Year: {get('date')}\n"
        f"Length: {fmt_time(info.length)}\n"
        f"Bitrate: {int(info.bitrate / 1000)} kbps\n"
        f"Sample rate: {info.sample_rate} Hz\n"
        f"Channels: {'stereo' if info.channels == 2 else 'mono'}\n"
        f"Size: {size:.1f} MB"
    )


def parse_time(s):
    parts = s.strip().replace(",", ".").split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    return sec


def parse_range(text):
    a, b = re.split(r"\s*[-–—]\s*|\s+to\s+", text.strip(), maxsplit=1)
    return parse_time(a), parse_time(b)


async def make_thumb(path):
    raw = newpath(".jpg")
    if not extract_cover(path, raw):
        return None
    thumb = newpath(".jpg")
    try:
        await ffmpeg(
            "-i", raw, "-frames:v", "1",
            "-vf", "scale=320:320:force_original_aspect_ratio=increase,crop=320:320",
            "-q:v", "6", thumb,
        )
    except Exception:
        return None
    return thumb


def make_disc(cover_path, out_png, size=480):
    from PIL import Image, ImageDraw, ImageOps

    k = 2
    S = 640 * k
    c = S // 2
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rnd = random.Random(7)

    d.ellipse((10 * k, 10 * k, S - 10 * k, S - 10 * k), fill=(18, 18, 20, 255))
    for r in range(180 * k, 305 * k, 5 * k):
        shade = rnd.randint(28, 48)
        d.ellipse((c - r, c - r, c + r, c + r), outline=(shade, shade, shade + 4, 255), width=k)
    for _ in range(30):
        r = rnd.randint(185 * k, 300 * k)
        start = rnd.randint(0, 359)
        d.arc(
            (c - r, c - r, c + r, c + r),
            start,
            start + rnd.randint(15, 50),
            fill=(95, 95, 105, 255),
            width=2 * k,
        )

    L = 170 * k
    art = None
    if cover_path and os.path.exists(cover_path):
        try:
            art = ImageOps.fit(Image.open(cover_path).convert("RGB"), (2 * L, 2 * L))
        except Exception:
            art = None
    if art is None:
        art = Image.new("RGB", (2 * L, 2 * L), (124, 58, 237))
    mask = Image.new("L", (2 * L, 2 * L), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, 2 * L - 1, 2 * L - 1), fill=255)
    img.paste(art, (c - L, c - L), mask)
    d.ellipse((c - 14 * k, c - 14 * k, c + 14 * k, c + 14 * k), fill=(20, 20, 22, 255))

    bg = Image.new("RGBA", (S, S), (13, 13, 16, 255))
    bg.alpha_composite(img)
    bg.convert("RGB").resize((size, size), Image.LANCZOS).save(out_png)


async def make_spin_video(path, out, seconds=60):
    size, fps, turn = 480, 25, 2
    cover, disc, spin = newpath(".jpg"), newpath(".png"), newpath(".mp4")
    has_cover = extract_cover(path, cover)
    await asyncio.to_thread(make_disc, cover if has_cover else None, disc, size)

    await ffmpeg(
        "-loop", "1", "-framerate", str(fps), "-i", disc, "-t", str(turn),
        "-vf", f"rotate=a=2*PI*t/{turn}:c=0x0d0d10:ow={size}:oh={size},format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-g", str(fps * turn), spin,
    )
    length = min(seconds, duration_of(path) or seconds)
    await ffmpeg(
        "-stream_loop", "-1", "-i", spin, "-i", path,
        "-map", "0:v", "-map", "1:a", "-t", f"{length:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "-shortest",
        "-movflags", "+faststart", out,
    )


# ---------- menus (two pages) ----------

def menu(page=1):
    def b(text, data):
        return InlineKeyboardButton(text=text, callback_data=data)

    if page == 2:
        rows = [
            [b("⏩ Faster", "fast"), b("⏪ Slower", "slow")],
            [b("🎚 Custom speed", "speed")],
            [b("🌙 Slowed + reverb", "slowrev"), b("⚡ Nightcore", "nightcore")],
            [b("🔊 Bass boost", "bass"), b("🎧 8D", "8d")],
            [b("🔁 Echo", "echo"), b("📻 Radio", "radio")],
            [b("📢 Louder", "loud"), b("🔈 Quieter", "quiet")],
            [b("🎤 Karaoke", "karaoke"), b("↩️ Reverse", "reverse")],
            [b("◀️ Back", "page1"), b("↩️ Undo", "undo")],
        ]
    else:
        rows = [
            [b("✏️ Title", "t_title"), b("🎤 Artist", "t_artist")],
            [b("💿 Album", "t_album"), b("📅 Year", "t_year")],
            [b("🖼 Cover", "cover")],
            [b("🗣 Voice message", "voice"), b("💿 Video circle", "video")],
            [b("✂️ Trim", "trim"), b("🌅 Fade in/out", "fade")],
            [b("ℹ️ Info", "info"), b("📊 Waveform", "wave")],
            [b("↩️ Undo", "undo"), b("🎛 More effects ▶️", "page2")],
        ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def deliver(target: Message, path):
    title, artist = read_tags(path)
    name = re.sub(r'[\\/:*?"<>|]', "", f"{artist + ' - ' if artist else ''}{title or 'track'}") + ".mp3"
    thumb = await make_thumb(path)
    duration = int(duration_of(path)) or None

    async def send(with_thumb):
        kw = dict(title=title, performer=artist, duration=duration, reply_markup=menu(1))
        if with_thumb and thumb:
            kw["thumbnail"] = FSInputFile(thumb)
        await target.answer_audio(FSInputFile(path, filename=name), **kw)

    try:
        await send(True)
    except Exception as e:
        if not thumb:
            raise
        print(f"Sending with a thumbnail failed ({e}); sending without it")
        await send(False)


async def commit_edit(state: FSMContext, old, new):
    data = await state.get_data()
    history = (data.get("history") or [])[-9:] + [old]
    await state.update_data(path=new, history=history)
    await asyncio.to_thread(db_bump, "edits")


async def copy_for_edit(path):
    new = newpath(".mp3")
    await asyncio.to_thread(shutil.copy2, path, new)
    return new


async def transform(target: Message, state: FSMContext, path, *opts):
    new = newpath(".mp3")
    try:
        await ffmpeg("-i", path, "-vn", *opts, "-c:a", "libmp3lame", "-q:a", "2", new)
    except Exception as e:
        await target.answer(f"Error: {e}")
        return False
    copy_tags(path, new)
    await commit_edit(state, path, new)
    await deliver(target, new)
    return True


async def current_path(c: CallbackQuery, state: FSMContext):
    path = (await state.get_data()).get("path")
    if not path or not os.path.exists(path):
        await c.answer("Send me a track first", show_alert=True)
        return None
    return path


# ---------- errors ----------

@dp.error()
async def on_error(event: ErrorEvent):
    traceback.print_exception(event.exception)
    reason = f"{type(event.exception).__name__}: {str(event.exception)[:200]}"
    text = f"⚠️ Something went wrong. Please try again, or contact {SUPPORT}.\n\n({reason})"
    update = event.update
    try:
        if update.message:
            await update.message.answer(text)
        elif update.callback_query:
            await update.callback_query.answer("Something went wrong", show_alert=True)
            if update.callback_query.message:
                await update.callback_query.message.answer(text)
    except Exception:
        pass


# ---------- commands ----------

@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.set_state(None)
    await m.answer(START_TEXT.format(name=m.from_user.first_name or "friend"))


@dp.message(Command("help"))
async def help_cmd(m: Message):
    await m.answer(HELP_TEXT)


@dp.message(Command("support"))
async def support(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💬 Contact support", url=f"https://t.me/{SUPPORT.lstrip('@')}")
    ]])
    await m.answer(f"Need help or found a problem? Write to {SUPPORT}", reply_markup=kb)


@dp.message(Command("about"))
async def about(m: Message):
    await m.answer(ABOUT_TEXT)


@dp.message(Command("myid"))
async def myid(m: Message):
    await m.answer(f"Your Telegram ID: {m.from_user.id}")


@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.set_state(None)
    await m.answer("Cancelled.")


@dp.message(Command("stats"))
async def stats(m: Message):
    if not ADMIN_IDS:
        await m.answer("Admin commands are off. Send /myid, then put your number in ADMIN_IDS in bot.py.")
        return
    if not is_admin(m.from_user.id):
        await m.answer("This command is for the bot owner only.")
        return
    users = db("SELECT COUNT(*) FROM users", fetch=True)[0][0]
    await m.answer(
        "📊 Statistics\n"
        f"Users: {users}\n"
        f"Tracks received: {db_stat('tracks')}\n"
        f"Edits made: {db_stat('edits')}"
    )


@dp.message(Command("broadcast"))
async def broadcast(m: Message, command: CommandObject):
    if not ADMIN_IDS:
        await m.answer("Admin commands are off. Send /myid, then put your number in ADMIN_IDS in bot.py.")
        return
    if not is_admin(m.from_user.id):
        await m.answer("This command is for the bot owner only.")
        return
    text = (command.args or "").strip()
    if not text:
        await m.answer("Usage: /broadcast your message")
        return
    ids = [r[0] for r in db("SELECT id FROM users", fetch=True)]
    status = await m.answer(f"Sending to {len(ids)} users...")
    ok = failed = 0
    for uid in ids:
        try:
            await bot.send_message(uid, text)
            ok += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await status.edit_text(f"Done. Delivered: {ok}, failed: {failed}")


@dp.callback_query(F.data == "check_sub")
async def check_sub(c: CallbackQuery):
    status, raw = await subscription_status(c.from_user.id)
    if status == "yes":
        await c.answer("Thank you! ✅")
        try:
            await c.message.edit_text("✅ Subscription confirmed. Send me an MP3 file to begin.")
        except Exception:
            await c.message.answer("✅ Subscription confirmed. Send me an MP3 file to begin.")
    elif status == "no":
        await c.answer(
            f"Telegram does not show you as a member of {CHANNEL} yet (status: {raw}). "
            "Open the channel, press Subscribe / Join, then tap Check again.",
            show_alert=True,
        )
    else:
        await c.answer("Cannot check the subscription right now. Try again later.", show_alert=True)


# ---------- receiving a track ----------

@dp.message(F.audio | (F.document & F.document.mime_type.startswith("audio/")))
async def got_audio(m: Message, state: FSMContext):
    await state.clear()
    cleanup()
    f = m.audio or m.document
    if f.file_size and f.file_size > MAX_DOWNLOAD:
        await m.answer("This file is too big. Telegram bots can only download files up to 20 MB.")
        return
    wait = await m.answer("Downloading...")
    src, path = newpath(".src"), newpath(".mp3")
    try:
        await bot.download(f, destination=src, timeout=120)
        if f.mime_type == "audio/mpeg":
            try:
                await ffmpeg("-i", src, "-vn", "-c:a", "copy", path)
            except RuntimeError:
                await ffmpeg("-i", src, "-vn", "-c:a", "libmp3lame", "-q:a", "2", path)
        else:
            await ffmpeg("-i", src, "-vn", "-c:a", "libmp3lame", "-q:a", "2", path)
        copy_tags(src, path)
    except Exception as e:
        await wait.edit_text(f"Could not read this file: {e}")
        return
    await state.update_data(path=path, history=[])
    await asyncio.to_thread(db_bump, "tracks")
    await wait.delete()
    await m.answer("What do you want to do with this track?", reply_markup=menu(1))


# --- menu pages and undo ---

@dp.callback_query(F.data.in_({"page1", "page2"}))
async def change_page(c: CallbackQuery):
    await c.message.edit_reply_markup(reply_markup=menu(1 if c.data == "page1" else 2))
    await c.answer()


@dp.callback_query(F.data == "undo")
async def undo(c: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    history = [p for p in (data.get("history") or []) if os.path.exists(p)]
    if not history:
        await c.answer("Nothing to undo", show_alert=True)
        return
    previous = history.pop()
    await state.update_data(path=previous, history=history)
    await c.answer("Undone ↩️")
    await deliver(c.message, previous)


# --- text tags (title, artist, album, year) ---

@dp.callback_query(F.data.in_(set(FIELDS)))
async def ask_text(c: CallbackQuery, state: FSMContext):
    if not await current_path(c, state):
        return
    key, label = FIELDS[c.data]
    await state.update_data(field=key)
    await state.set_state(Edit.text)
    await c.message.answer(f"Send the new {label}: (or /cancel)")
    await c.answer()


@dp.message(Edit.text, F.text)
async def new_text(m: Message, state: FSMContext):
    data = await state.get_data()
    old = data["path"]
    new = await copy_for_edit(old)
    set_tag(new, data["field"], m.text)
    await commit_edit(state, old, new)
    await state.set_state(None)
    await deliver(m, new)


# --- cover ---

@dp.callback_query(F.data == "cover")
async def ask_cover(c: CallbackQuery, state: FSMContext):
    if not await current_path(c, state):
        return
    await state.set_state(Edit.cover)
    await c.message.answer("Send the new cover picture: (or /cancel)")
    await c.answer()


@dp.message(Edit.cover, F.photo | (F.document & F.document.mime_type.startswith("image/")))
async def new_cover(m: Message, state: FSMContext):
    old = (await state.get_data())["path"]
    file = m.photo[-1] if m.photo else m.document
    raw, img = newpath(".img"), newpath(".jpg")
    try:
        await bot.download(file, destination=raw, timeout=120)
        await ffmpeg(
            "-i", raw, "-frames:v", "1",
            "-vf", "scale='min(1000,iw)':'min(1000,ih)':force_original_aspect_ratio=decrease",
            "-q:v", "3", img,
        )
        new = await copy_for_edit(old)
        set_cover(new, img)
    except Exception as e:
        await m.answer(f"Could not use this picture: {e}")
        return
    await commit_edit(state, old, new)
    await state.set_state(None)
    await m.answer("✅ Cover updated. Sending the track...")
    await deliver(m, new)


@dp.message(Edit.cover)
async def cover_wrong(m: Message):
    await m.answer("Please send a picture (as a photo), or /cancel.")


# --- audio effects ---

@dp.callback_query(F.data.in_(set(EFFECTS)))
async def effects(c: CallbackQuery, state: FSMContext):
    path = await current_path(c, state)
    if not path:
        return
    await c.answer("Processing...")
    await transform(c.message, state, path, "-af", EFFECTS[c.data])


@dp.callback_query(F.data == "fade")
async def fade(c: CallbackQuery, state: FSMContext):
    path = await current_path(c, state)
    if not path:
        return
    await c.answer("Processing...")
    total = duration_of(path)
    d = max(0.5, min(3.0, total / 4))
    af = f"afade=t=in:d={d:.2f},afade=t=out:st={max(0.0, total - d):.2f}:d={d:.2f}"
    await transform(c.message, state, path, "-af", af)


# --- custom speed ---

@dp.callback_query(F.data == "speed")
async def ask_speed(c: CallbackQuery, state: FSMContext):
    if not await current_path(c, state):
        return
    await state.set_state(Edit.speed)
    await c.message.answer(
        "Send the speed as a number from 0.5 to 2.0 (1 = normal, 1.5 = faster, "
        "0.8 = slower). Or /cancel"
    )
    await c.answer()


@dp.message(Edit.speed, F.text)
async def do_speed(m: Message, state: FSMContext):
    path = (await state.get_data())["path"]
    try:
        x = float(m.text.strip().lower().rstrip("x").replace(",", "."))
        if not 0.5 <= x <= 2.0:
            raise ValueError
    except ValueError:
        await m.answer("Please send a number between 0.5 and 2.0, for example 1.5 (or /cancel).")
        return
    await state.set_state(None)
    await transform(m, state, path, "-af", f"atempo={x:.3f}")


# --- trim ---

@dp.callback_query(F.data == "trim")
async def ask_trim(c: CallbackQuery, state: FSMContext):
    if not await current_path(c, state):
        return
    await state.set_state(Edit.trim)
    await c.message.answer("Send the part to keep as start-end, for example 0:30-1:15 (or /cancel)")
    await c.answer()


@dp.message(Edit.trim, F.text)
async def do_trim(m: Message, state: FSMContext):
    path = (await state.get_data())["path"]
    try:
        start, end = parse_range(m.text)
        end = min(end, duration_of(path) or end)
        if start < 0 or start >= end:
            raise ValueError
    except Exception:
        await m.answer("Please send it like 0:30-1:15 (start-end), or /cancel.")
        return
    await state.set_state(None)
    await transform(m, state, path, "-ss", f"{start:.2f}", "-to", f"{end:.2f}")


# --- info and waveform ---

@dp.callback_query(F.data == "info")
async def info(c: Callback
