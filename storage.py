"""SQLite storage: users and their settings, schedules per operator, notifications already sent."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date

Interval = tuple[int, int]
LEAD_CHOICES = (5, 15, 30, 60)
TOGGLES = ("warn_off", "warn_on", "notify_new", "quiet")
DEFAULT_OPERATOR = "zakarpattia-oe"  # what every user had before regions were added


@dataclass
class User:
    user_id: int
    operator: str | None = None
    grp: str | None = None
    #: for operators that publish per address: the key their source needs
    address: str | None = None
    address_label: str | None = None
    lead: int = 30
    warn_off: bool = True
    warn_on: bool = True
    notify_new: bool = True
    quiet: bool = False

    @property
    def subscribed(self) -> bool:
        return bool(self.operator and self.grp)


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY,
    operator      TEXT,
    grp           TEXT,
    address       TEXT,
    address_label TEXT,
    lead          INTEGER NOT NULL DEFAULT 30,
    warn_off      INTEGER NOT NULL DEFAULT 1,
    warn_on       INTEGER NOT NULL DEFAULT 1,
    notify_new    INTEGER NOT NULL DEFAULT 1,
    quiet         INTEGER NOT NULL DEFAULT 0,
    created       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS op_schedules (
    operator  TEXT NOT NULL,
    day       TEXT NOT NULL,
    grp       TEXT NOT NULL,
    intervals TEXT,            -- JSON [[start_min, end_min], ...]; NULL = hours not readable
    PRIMARY KEY (operator, day, grp)
);
CREATE TABLE IF NOT EXISTS op_images (
    operator TEXT NOT NULL,
    day      TEXT NOT NULL,
    url      TEXT NOT NULL,
    PRIMARY KEY (operator, day)
);
CREATE TABLE IF NOT EXISTS sent (
    user_id INTEGER NOT NULL,
    key     TEXT NOT NULL,
    day     TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class Storage:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock, self.db:
            self._migrate()
            self.db.executescript(SCHEMA)

    def _migrate(self) -> None:
        """Databases from the Zakarpattia-only version: keep users, refetch schedules."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(users)")}
        if cols and "operator" not in cols:
            for col in ("operator TEXT", "address TEXT", "address_label TEXT"):
                self.db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            self.db.execute("UPDATE users SET operator=? WHERE grp IS NOT NULL", (DEFAULT_OPERATOR,))
        self.db.execute("DROP TABLE IF EXISTS schedules")
        self.db.execute("DROP TABLE IF EXISTS images")
        if self._has("meta"):
            self.db.execute("DELETE FROM meta WHERE key='initialized'")

    def _has(self, table: str) -> bool:
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    # ---------- users ----------

    def user(self, user_id: int) -> User:
        with self.lock:
            row = self.db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        if row is None:
            return User(user_id)
        return User(row["user_id"], row["operator"], row["grp"], row["address"], row["address_label"],
                    row["lead"], *(bool(row[t]) for t in TOGGLES))

    def users(self, operator: str | None = None, grp: str | None = None) -> list[User]:
        sql, args = "SELECT user_id FROM users WHERE grp IS NOT NULL AND operator IS NOT NULL", []
        if operator:
            sql += " AND operator=?"
            args.append(operator)
        if grp:
            sql += " AND grp=?"
            args.append(grp)
        with self.lock:
            ids = [r[0] for r in self.db.execute(sql, args)]
        return [self.user(i) for i in ids]

    def operators_in_use(self) -> dict[str, set[str]]:
        """operator -> addresses its subscribers need (empty for operators without per-address data)."""
        with self.lock:
            rows = self.db.execute(
                "SELECT operator, address FROM users WHERE operator IS NOT NULL AND grp IS NOT NULL"
            ).fetchall()
        used: dict[str, set[str]] = {}
        for r in rows:
            used.setdefault(r["operator"], set())
            if r["address"]:
                used[r["operator"]].add(r["address"])
        return used

    def subscribe(self, user_id: int, operator: str, grp: str,
                  address: str | None = None, address_label: str | None = None) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO users(user_id, operator, grp, address, address_label) VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET operator=excluded.operator, grp=excluded.grp, "
                "address=excluded.address, address_label=excluded.address_label",
                (user_id, operator, grp, address, address_label),
            )

    def set_lead(self, user_id: int, minutes: int) -> None:
        if minutes not in LEAD_CHOICES:
            raise ValueError(minutes)
        with self.lock, self.db:
            self.db.execute("UPDATE users SET lead=? WHERE user_id=?", (minutes, user_id))

    def toggle(self, user_id: int, name: str) -> None:
        if name not in TOGGLES:
            raise ValueError(name)
        with self.lock, self.db:
            self.db.execute(f"UPDATE users SET {name}=1-{name} WHERE user_id=?", (user_id,))

    def remove_user(self, user_id: int) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
            self.db.execute("DELETE FROM sent WHERE user_id=?", (user_id,))

    def stats(self) -> dict[str, int]:
        with self.lock:
            rows = self.db.execute(
                "SELECT COALESCE(operator, '—') AS op, COUNT(*) FROM users GROUP BY op ORDER BY 2 DESC"
            ).fetchall()
        return {r[0]: r[1] for r in rows}

    # ---------- schedules ----------

    def schedule(self, operator: str, day: date) -> dict[str, list[Interval] | None]:
        with self.lock:
            rows = self.db.execute("SELECT grp, intervals FROM op_schedules WHERE operator=? AND day=?",
                                   (operator, day.isoformat())).fetchall()
        return {r["grp"]: None if r["intervals"] is None else [tuple(i) for i in json.loads(r["intervals"])]
                for r in rows}

    def save_schedule(self, operator: str, day: date, groups: dict[str, list[Interval] | None],
                      image_url: str | None = None) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM op_schedules WHERE operator=? AND day=?", (operator, day.isoformat()))
            self.db.executemany(
                "INSERT INTO op_schedules(operator, day, grp, intervals) VALUES(?, ?, ?, ?)",
                [(operator, day.isoformat(), g, None if v is None else json.dumps(v)) for g, v in groups.items()],
            )
            if image_url:
                self.db.execute("INSERT OR REPLACE INTO op_images(operator, day, url) VALUES(?, ?, ?)",
                                (operator, day.isoformat(), image_url))

    def image_url(self, operator: str, day: date) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT url FROM op_images WHERE operator=? AND day=?",
                                  (operator, day.isoformat())).fetchone()
        return row[0] if row else None

    # ---------- sent notifications ----------

    def mark_sent(self, user_id: int, key: str, day: date) -> bool:
        """True the first time a (user, key) is marked: send then, skip later."""
        with self.lock, self.db:
            cur = self.db.execute("INSERT OR IGNORE INTO sent(user_id, key, day) VALUES(?, ?, ?)",
                                  (user_id, key, day.isoformat()))
            return cur.rowcount == 1

    def forget_before(self, day: date) -> None:
        with self.lock, self.db:
            for table in ("sent", "op_schedules", "op_images"):
                self.db.execute(f"DELETE FROM {table} WHERE day<?", (day.isoformat(),))

    # ---------- meta ----------

    def meta(self, key: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))
