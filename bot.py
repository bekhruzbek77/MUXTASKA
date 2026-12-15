import asyncio
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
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