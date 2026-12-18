import os
from pathlib import Path
from zoneinfo import ZoneInfo


def _int_set(value: str) -> set[int]:
    return {int(x) for x in value.replace(" ", "").split(",") if x}


# ── Telegram ────────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL = os.getenv("CHANNEL", "@Donithezcrmp")          # обязательная подписка + реклама
CHANNEL_URL = "https://t.me/Donithezcrmp"
REVIEWS_URL = "https://t.me/repdonithez"
PROJECT_CONTACT = "Dev_donithez"                         # без @
ADMIN_IDS = _int_set(os.getenv("ADMIN_IDS", ""))

# ── Хранилище ───────────────────────────────────────────────────────────────
DB_PATH = os.getenv("DB_PATH", "data/bot.db")            # на Railway: /data/bot.db (Volume)
JOBS_DIR = Path(os.getenv("JOBS_DIR", "/tmp/jobs"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Almaty"))       # для дневного лимита сборок

# ── Тарифы ──────────────────────────────────────────────────────────────────
FREE_DAILY_LIMIT = 10
PREMIUM_PRICE = 100                                      # ⭐
PREMIUM_DAYS = int(os.getenv("PREMIUM_DAYS", "30"))
AD_TARIFFS = {1: 15, 2: 25, 5: 30, 15: 50, 24: 75}       # часы -> ⭐
AD_MAX_CHARS = 1000

# ── Сборка ──────────────────────────────────────────────────────────────────
MAX_UPLOAD_BYTES = 20 * 1024 * 1024                      # лимит скачивания файла ботом
MAX_RESULT_BYTES = 49 * 1024 * 1024                      # лимит отправки файла ботом
MAX_UNPACKED_BYTES = 300 * 1024 * 1024
MAX_ARCHIVE_FILES = 5000
MAX_FILE_BYTES = 256 * 1024 * 1024                       # RLIMIT_FSIZE для сборки
BUILD_TIMEOUT = int(os.getenv("BUILD_TIMEOUT", "180"))   # сек. стеночного времени
BUILD_CPU_SECONDS = int(os.getenv("BUILD_CPU_SECONDS", "170"))
MAX_PARALLEL_BUILDS = int(os.getenv("MAX_PARALLEL_BUILDS", "2"))
JOB_UID_BASE = int(os.getenv("JOB_UID_BASE", "20000"))   # отдельный uid на каждую сборку (если бот запущен от root)

NDK_HOME = os.getenv("ANDROID_NDK_HOME", "/opt/android-ndk")
PAWNCC = os.getenv("PAWNCC", "pawncc")
PAWN_INCLUDE_DIRS = [
    Path(p) for p in os.getenv(
        "PAWN_INCLUDE_DIRS", "/opt/pawn/omp-stdlib,/opt/pawn/include,pawn_include"
    ).split(",") if p
]
