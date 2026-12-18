import asyncio
import time
from datetime import datetime
from pathlib import Path

import aiosqlite

import config

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users (
    user_id   INTEGER PRIMARY KEY,
    username  TEXT,
    joined_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS usage (
    user_id INTEGER NOT NULL,
    day     TEXT    NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);

CREATE TABLE IF NOT EXISTS premium (
    user_id INTEGER PRIMARY KEY,
    until   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS promos (
    code     TEXT PRIMARY KEY,
    percent  INTEGER NOT NULL,
    max_uses INTEGER,
    uses     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS promo_activations (
    user_id INTEGER NOT NULL,
    code    TEXT    NOT NULL,
    PRIMARY KEY (user_id, code)
);

CREATE TABLE IF NOT EXISTS user_promo (
    user_id INTEGER PRIMARY KEY,
    code    TEXT    NOT NULL,
    percent INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ads (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    hours      INTEGER NOT NULL,
    stars      INTEGER NOT NULL,
    charge_id  TEXT UNIQUE,
    text       TEXT,
    message_id INTEGER,
    status     TEXT NOT NULL,          -- awaiting_text | live | done | removed
    created_at INTEGER NOT NULL,
    expires_at INTEGER
);
"""


def today_key() -> str:
    return datetime.now(config.TZ).strftime("%Y-%m-%d")


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None
        self.lock = asyncio.Lock()

    async def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    # ── users ───────────────────────────────────────────────────────────────
    async def add_user(self, user_id: int, username: str | None) -> None:
        async with self.lock:
            await self.conn.execute(
                "INSERT INTO users(user_id, username, joined_at) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
                (user_id, username, int(time.time())),
            )
            await self.conn.commit()

    async def all_user_ids(self) -> list[int]:
        async with self.lock:
            cur = await self.conn.execute("SELECT user_id FROM users")
            return [r[0] for r in await cur.fetchall()]

    # ── квота сборок ────────────────────────────────────────────────────────
    async def get_usage(self, user_id: int) -> int:
        async with self.lock:
            cur = await self.conn.execute(
                "SELECT count FROM usage WHERE user_id=? AND day=?", (user_id, today_key())
            )
            row = await cur.fetchone()
            return row[0] if row else 0

    async def inc_usage(self, user_id: int) -> None:
        async with self.lock:
            await self.conn.execute(
                "INSERT INTO usage(user_id, day, count) VALUES(?,?,1) "
                "ON CONFLICT(user_id, day) DO UPDATE SET count=count+1",
                (user_id, today_key()),
            )
            await self.conn.commit()

    # ── премиум ─────────────────────────────────────────────────────────────
    async def get_premium_until(self, user_id: int) -> int | None:
        async with self.lock:
            cur = await self.conn.execute("SELECT until FROM premium WHERE user_id=?", (user_id,))
            row = await cur.fetchone()
        if row and row[0] > time.time():
            return row[0]
        return None

    async def grant_premium(self, user_id: int, days: int) -> int:
        async with self.lock:
            cur = await self.conn.execute("SELECT until FROM premium WHERE user_id=?", (user_id,))
            row = await cur.fetchone()
            start = max(int(time.time()), row[0] if row else 0)
            until = start + days * 86400
            await self.conn.execute(
                "INSERT INTO premium(user_id, until) VALUES(?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET until=excluded.until",
                (user_id, until),
            )
            await self.conn.commit()
            return until

    # ── промокоды ───────────────────────────────────────────────────────────
    async def create_promo(self, code: str, percent: int, max_uses: int | None) -> None:
        async with self.lock:
            await self.conn.execute(
                "INSERT INTO promos(code, percent, max_uses, uses) VALUES(?,?,?,0) "
                "ON CONFLICT(code) DO UPDATE SET percent=excluded.percent, max_uses=excluded.max_uses",
                (code.upper(), percent, max_uses),
            )
            await self.conn.commit()

    async def delete_promo(self, code: str) -> bool:
        async with self.lock:
            cur = await self.conn.execute("DELETE FROM promos WHERE code=?", (code.upper(),))
            await self.conn.commit()
            return cur.rowcount > 0

    async def redeem_promo(self, user_id: int, code: str) -> tuple[str, int]:
        """Возвращает (статус, процент). Статусы: ok | not_found | already_used | exhausted | has_active."""
        code = code.strip().upper()
        async with self.lock:
            cur = await self.conn.execute(
                "SELECT percent, max_uses, uses FROM promos WHERE code=?", (code,)
            )
            promo = await cur.fetchone()
            if not promo:
                return "not_found", 0
            percent, max_uses, uses = promo

            cur = await self.conn.execute(
                "SELECT 1 FROM promo_activations WHERE user_id=? AND code=?", (user_id, code)
            )
            if await cur.fetchone():
                return "already_used", 0
            if max_uses is not None and uses >= max_uses:
                return "exhausted", 0
            cur = await self.conn.execute("SELECT 1 FROM user_promo WHERE user_id=?", (user_id,))
            if await cur.fetchone():
                return "has_active", 0

            await self.conn.execute(
                "INSERT INTO promo_activations(user_id, code) VALUES(?,?)", (user_id, code)
            )
            await self.conn.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (code,))
            await self.conn.execute(
                "INSERT INTO user_promo(user_id, code, percent) VALUES(?,?,?)",
                (user_id, code, percent),
            )
            await self.conn.commit()
            return "ok", percent

    async def get_active_promo(self, user_id: int) -> tuple[str, int] | None:
        async with self.lock:
            cur = await self.conn.execute(
                "SELECT code, percent FROM user_promo WHERE user_id=?", (user_id,)
            )
            row = await cur.fetchone()
            return (row[0], row[1]) if row else None

    async def consume_promo(self, user_id: int) -> None:
        async with self.lock:
            await self.conn.execute("DELETE FROM user_promo WHERE user_id=?", (user_id,))
            await self.conn.commit()

    # ── реклама ─────────────────────────────────────────────────────────────
    async def create_ad(self, user_id: int, hours: int, stars: int, charge_id: str) -> int | None:
        async with self.lock:
            try:
                cur = await self.conn.execute(
                    "INSERT INTO ads(user_id, hours, stars, charge_id, status, created_at) "
                    "VALUES(?,?,?,?, 'awaiting_text', ?)",
                    (user_id, hours, stars, charge_id, int(time.time())),
                )
                await self.conn.commit()
                return cur.lastrowid
            except aiosqlite.IntegrityError:
                return None  # повторная доставка того же платежа

    async def get_awaiting_ad(self, user_id: int) -> dict | None:
        async with self.lock:
            cur = await self.conn.execute(
                "SELECT id, hours FROM ads WHERE user_id=? AND status='awaiting_text' "
                "ORDER BY id LIMIT 1",
                (user_id,),
            )
            row = await cur.fetchone()
            return {"id": row[0], "hours": row[1]} if row else None

    async def activate_ad(self, ad_id: int, text: str, message_id: int, expires_at: int) -> None:
        async with self.lock:
            await self.conn.execute(
                "UPDATE ads SET text=?, message_id=?, expires_at=?, status='live' WHERE id=?",
                (text, message_id, expires_at, ad_id),
            )
            await self.conn.commit()

    async def expired_ads(self) -> list[dict]:
        async with self.lock:
            cur = await self.conn.execute(
                "SELECT id, message_id FROM ads WHERE status='live' AND expires_at<=?",
                (int(time.time()),),
            )
            return [{"id": r[0], "message_id": r[1]} for r in await cur.fetchall()]

    async def get_ad(self, ad_id: int) -> dict | None:
        async with self.lock:
            cur = await self.conn.execute(
                "SELECT id, message_id, status FROM ads WHERE id=?", (ad_id,)
            )
            row = await cur.fetchone()
            return {"id": row[0], "message_id": row[1], "status": row[2]} if row else None

    async def set_ad_status(self, ad_id: int, status: str) -> None:
        async with self.lock:
            await self.conn.execute("UPDATE ads SET status=? WHERE id=?", (status, ad_id))
            await self.conn.commit()

    # ── статистика ──────────────────────────────────────────────────────────
    async def stats(self) -> dict:
        async with self.lock:
            now = int(time.time())
            out = {}
            for key, sql, args in [
                ("users", "SELECT COUNT(*) FROM users", ()),
                ("premium", "SELECT COUNT(*) FROM premium WHERE until>?", (now,)),
                ("ads_live", "SELECT COUNT(*) FROM ads WHERE status='live'", ()),
                ("ads_total", "SELECT COUNT(*) FROM ads", ()),
                ("builds_today", "SELECT COALESCE(SUM(count),0) FROM usage WHERE day=?", (today_key(),)),
            ]:
                cur = await self.conn.execute(sql, args)
                out[key] = (await cur.fetchone())[0]
            return out
