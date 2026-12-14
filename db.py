"""Хранилище состояния: SQLite (настройки, белый список, лог отписок)."""
import sqlite3
import threading
from datetime import date

import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credentials (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS whitelist (
    pk       TEXT PRIMARY KEY,
    username TEXT
);
CREATE TABLE IF NOT EXISTS unfollow_log (
    pk       TEXT PRIMARY KEY,
    username TEXT,
    ts       INTEGER
);
"""


def _conn():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    with _lock, _conn() as conn:
        conn.executescript(SCHEMA)


# ------------------------------------------------------------------ settings

def get_setting(key, default=None):
    with _lock, _conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default


def set_setting(key, value):
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


# --------------------------------------------------------------- credentials

def set_credentials(username, password):
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT INTO credentials (id, username, password) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET username = excluded.username, password = excluded.password",
            (username, password),
        )


def get_credentials():
    with _lock, _conn() as conn:
        row = conn.execute("SELECT username, password FROM credentials WHERE id = 1").fetchone()
        return (row["username"], row["password"]) if row else None


def clear_credentials():
    with _lock, _conn() as conn:
        conn.execute("DELETE FROM credentials")


# ----------------------------------------------------------------- whitelist

def whitelist_pks():
    with _lock, _conn() as conn:
        return {row["pk"] for row in conn.execute("SELECT pk FROM whitelist")}


def whitelist_list():
    with _lock, _conn() as conn:
        return [
            (row["pk"], row["username"])
            for row in conn.execute("SELECT pk, username FROM whitelist ORDER BY username")
        ]


def whitelist_add(pk, username):
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT INTO whitelist (pk, username) VALUES (?, ?) "
            "ON CONFLICT(pk) DO UPDATE SET username = excluded.username",
            (pk, username),
        )


def whitelist_remove(pk):
    with _lock, _conn() as conn:
        conn.execute("DELETE FROM whitelist WHERE pk = ?", (pk,))


def whitelist_clear():
    with _lock, _conn() as conn:
        conn.execute("DELETE FROM whitelist")


# ----------------------------------------------------------------- log / day

def add_log(pk, username):
    import time

    with _lock, _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO unfollow_log (pk, username, ts) VALUES (?, ?, ?)",
            (pk, username, int(time.time())),
        )


def log_count():
    with _lock, _conn() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM unfollow_log").fetchone()["n"]


def ensure_today():
    """Сбрасывает дневной счётчик, если наступил новый день."""
    today = date.today().isoformat()
    if get_setting("today") != today:
        set_setting("today", today)
        set_setting("today_count", "0")
        set_setting("notified_limit", "")
    return today
