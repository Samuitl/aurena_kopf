"""Eigene Datenbank des Kopfs (SQLite, WAL). Eine Verbindung je Thread."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from .settings import DEFAULT_SETTINGS, merged_defaults

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS settings (block TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1,
    address TEXT,
    lat REAL, lon REAL, geocoded_address TEXT,
    fuel_type TEXT NOT NULL DEFAULT 'DIE',
    consumption_l_100km REAL NOT NULL DEFAULT 7.0,
    routing_enabled INTEGER NOT NULL DEFAULT 1,
    max_km REAL, max_minutes REAL,
    states TEXT NOT NULL DEFAULT '[]',
    ntfy_mode TEXT NOT NULL DEFAULT 'main' CHECK (ntfy_mode IN ('main','own')),
    ntfy_topic TEXT,
    filters TEXT, margin TEXT, selling TEXT,          -- NULL = global übernehmen
    notes TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS categories (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS auction_fees (
    auction_id INTEGER PRIMARY KEY, buyer_premium_pct REAL, vat_pct REAL, note TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS lots (
    lot_id INTEGER PRIMARY KEY,
    auction_id INTEGER, auction_name TEXT, auction_categories TEXT,
    losnummer INTEGER, title TEXT, description TEXT, url TEXT, image_url TEXT, category_id INTEGER,
    street TEXT, postcode TEXT, city TEXT,
    start_price REAL, current_bid REAL, bid_count INTEGER, last_bid_at TEXT,
    ends_at TEXT, source_updated TEXT,
    stage TEXT NOT NULL DEFAULT 'new',
    stage_reason TEXT, stage_changed_at TEXT,
    eval_count INTEGER NOT NULL DEFAULT 0,
    fee_premium REAL, fee_vat REAL, fee_source TEXT,
    detail_requested_at TEXT, refresh_requested_at TEXT,
    final_price REAL, final_known INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL, last_synced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lots_stage ON lots(stage, ends_at);
CREATE INDEX IF NOT EXISTS idx_lots_auction ON lots(auction_id);
CREATE TABLE IF NOT EXISTS stage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, lot_id INTEGER NOT NULL, from_stage TEXT, to_stage TEXT,
    reason TEXT, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stage_log_lot ON stage_log(lot_id);
CREATE TABLE IF NOT EXISTS filter_results (
    lot_id INTEGER NOT NULL, profile_id INTEGER NOT NULL, passed INTEGER NOT NULL,
    failed_step TEXT, reason TEXT, at TEXT NOT NULL,
    PRIMARY KEY (lot_id, profile_id)
);
CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL, external_id TEXT NOT NULL UNIQUE, api_id TEXT,
    mode TEXT NOT NULL, status TEXT NOT NULL, requested_at TEXT NOT NULL, finished_at TEXT,
    last_polled_at TEXT, result TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_lot ON evaluations(lot_id, mode, id);
CREATE TABLE IF NOT EXISTS decisions (
    lot_id INTEGER NOT NULL, profile_id INTEGER NOT NULL,
    evaluation_id INTEGER, at TEXT NOT NULL,
    passed INTEGER NOT NULL, push INTEGER NOT NULL, reason TEXT,
    current_bid REAL, hard_limit REAL, target_bid REAL,
    profit_at_hard REAL, profit_at_target REAL, profit_at_current REAL, margin_pct_at_target REAL,
    value REAL, value_low REAL, fuel_cost REAL, km REAL, minutes REAL,
    breakdown TEXT, warnings TEXT,
    PRIMARY KEY (lot_id, profile_id)
);
CREATE TABLE IF NOT EXISTS overrides (
    lot_id INTEGER NOT NULL, profile_id INTEGER NOT NULL DEFAULT 0,   -- 0 = alle Profile
    action TEXT NOT NULL CHECK (action IN ('watch','ignore')),
    own_value REAL, note TEXT, at TEXT NOT NULL,
    PRIMARY KEY (lot_id, profile_id)
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id INTEGER NOT NULL, topic TEXT NOT NULL, kind TEXT NOT NULL,
    profile_ids TEXT, sent_at TEXT NOT NULL, ok INTEGER NOT NULL, title TEXT, payload TEXT, error TEXT,
    UNIQUE (lot_id, topic, kind)
);
CREATE TABLE IF NOT EXISTS geocode_cache (address TEXT PRIMARY KEY, lat REAL, lon REAL, provider TEXT, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS routes (
    key TEXT PRIMARY KEY, km REAL, minutes REAL, provider TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fuel_prices (
    key TEXT PRIMARY KEY, price REAL, stations TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    lot_id INTEGER PRIMARY KEY, final_price REAL, final_known INTEGER,
    best_profile_id INTEGER, hard_limit REAL, target_bid REAL, would_have_won INTEGER,
    notified INTEGER, sold_price REAL, sold_at TEXT, notes TEXT, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_usage (day TEXT NOT NULL, service TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, service));
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT, at TEXT NOT NULL);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def jload(s, default=None):
    if s is None or s == "":
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def jdump(v) -> str | None:
    return None if v is None else json.dumps(v, ensure_ascii=False)


class Store:
    def __init__(self, path: str, settings_defaults: dict | None = None):
        self.path = path
        self._local = threading.local()
        self._defaults = merged_defaults(settings_defaults)
        con = self.con
        con.executescript(SCHEMA)
        con.commit()

    @property
    def con(self) -> sqlite3.Connection:
        c = getattr(self._local, "con", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=NORMAL")      # WAL: sicher bei Absturz des Prozesses, viel schneller
            c.execute("PRAGMA foreign_keys=ON")
            self._local.con = c
        return c

    def execute(self, sql, args=()):
        return self.con.execute(sql, args)

    def one(self, sql, args=()):
        r = self.con.execute(sql, args).fetchone()
        return dict(r) if r else None

    def all(self, sql, args=()):
        return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def scalar(self, sql, args=()):
        r = self.con.execute(sql, args).fetchone()
        return r[0] if r else None

    # ---------------------------------------------------------- Einstellungen
    def settings(self) -> dict:
        out = {b: dict(v) for b, v in self._defaults.items()}
        for r in self.all("SELECT block, data FROM settings"):
            if r["block"] in out:
                out[r["block"]].update(jload(r["data"], {}))
        return out

    def save_settings_block(self, block: str, data: dict) -> None:
        if block not in DEFAULT_SETTINGS:
            raise KeyError(block)
        self.execute("INSERT INTO settings (block, data, updated_at) VALUES (?,?,?) "
                     "ON CONFLICT(block) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                     (block, jdump(data), iso()))

    # ---------------------------------------------------------------- Profile
    def _profile(self, r: dict | None) -> dict | None:
        if r is None:
            return None
        r["states"] = jload(r.get("states"), [])
        for b in ("filters", "margin", "selling"):
            r[b] = jload(r.get(b))
        r["active"] = bool(r["active"])
        r["routing_enabled"] = bool(r["routing_enabled"])
        return r

    def profiles(self, active_only=False) -> list[dict]:
        sql = "SELECT * FROM profiles" + (" WHERE active=1" if active_only else "") + " ORDER BY name"
        return [self._profile(r) for r in self.all(sql)]

    def profile(self, pid: int) -> dict | None:
        return self._profile(self.one("SELECT * FROM profiles WHERE id=?", (pid,)))

    def save_profile(self, data: dict, pid: int | None = None) -> int:
        cols = ["name", "active", "address", "lat", "lon", "geocoded_address", "fuel_type",
                "consumption_l_100km", "routing_enabled", "max_km", "max_minutes", "states",
                "ntfy_mode", "ntfy_topic", "filters", "margin", "selling", "notes"]
        vals = {}
        for c in cols:
            if c not in data:
                continue
            v = data[c]
            if c in ("states", "filters", "margin", "selling"):
                v = jdump(v)
            elif c in ("active", "routing_enabled"):
                v = 1 if v else 0
            vals[c] = v
        vals["updated_at"] = iso()
        if pid is None:
            vals["created_at"] = vals["updated_at"]
            keys = list(vals)
            cur = self.execute(f"INSERT INTO profiles ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                               [vals[k] for k in keys])
            return cur.lastrowid
        sets = ", ".join(f"{k}=?" for k in vals)
        self.execute(f"UPDATE profiles SET {sets} WHERE id=?", [*vals.values(), pid])
        return pid

    def delete_profile(self, pid: int) -> None:
        for t in ("filter_results", "decisions"):
            self.execute(f"DELETE FROM {t} WHERE profile_id=?", (pid,))
        self.execute("DELETE FROM overrides WHERE profile_id=?", (pid,))
        self.execute("DELETE FROM profiles WHERE id=?", (pid,))

    # ---------------------------------------------------------------- Posten
    def set_stage(self, lot_id: int, stage: str, reason: str = "") -> None:
        old = self.scalar("SELECT stage FROM lots WHERE lot_id=?", (lot_id,))
        if old == stage:
            if reason:
                self.execute("UPDATE lots SET stage_reason=? WHERE lot_id=?", (reason, lot_id))
            return
        t = iso()
        self.execute("UPDATE lots SET stage=?, stage_reason=?, stage_changed_at=? WHERE lot_id=?",
                     (stage, reason, t, lot_id))
        self.execute("INSERT INTO stage_log (lot_id, from_stage, to_stage, reason, at) VALUES (?,?,?,?,?)",
                     (lot_id, old, stage, reason, t))

    def lot(self, lot_id: int) -> dict | None:
        return self.one("SELECT * FROM lots WHERE lot_id=?", (lot_id,))

    def overrides_for(self, lot_id: int) -> dict[int, dict]:
        return {r["profile_id"]: r for r in self.all("SELECT * FROM overrides WHERE lot_id=?", (lot_id,))}

    def override(self, lot_id: int, profile_id: int) -> dict | None:
        ov = self.overrides_for(lot_id)
        return ov.get(profile_id) or ov.get(0)

    def latest_eval(self, lot_id: int, mode: str | None = None, done_only=False) -> dict | None:
        sql = "SELECT * FROM evaluations WHERE lot_id=?"
        args: list = [lot_id]
        if mode:
            sql += " AND mode=?"
            args.append(mode)
        if done_only:
            sql += " AND status IN ('done','insufficient_data')"
        r = self.one(sql + " ORDER BY id DESC LIMIT 1", args)
        if r:
            r["result"] = jload(r["result"])
        return r

    # ---------------------------------------------------------------- Zustand
    def get_state(self, key: str):
        r = self.one("SELECT value, at FROM state WHERE key=?", (key,))
        return (jload(r["value"]), parse_dt(r["at"])) if r else (None, None)

    def set_state(self, key: str, value) -> None:
        self.execute("INSERT INTO state (key, value, at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                     "SET value=excluded.value, at=excluded.at", (key, jdump(value), iso()))

    def count_usage(self, service: str, n: int = 1) -> int:
        day = now().date().isoformat()
        self.execute("INSERT INTO api_usage (day, service, n) VALUES (?,?,?) ON CONFLICT(day, service) "
                     "DO UPDATE SET n = n + excluded.n", (day, service, n))
        return self.usage(service)

    def usage(self, service: str) -> int:
        return self.scalar("SELECT n FROM api_usage WHERE day=? AND service=?",
                           (now().date().isoformat(), service)) or 0

    def purge(self, days: int) -> int:
        grenze = iso(now() - timedelta(days=days))
        ids = [r["lot_id"] for r in self.all(
            "SELECT lot_id FROM lots WHERE ends_at < ? "
            "AND lot_id NOT IN (SELECT lot_id FROM decisions WHERE passed=1) "
            "AND lot_id NOT IN (SELECT lot_id FROM notifications) AND lot_id NOT IN (SELECT lot_id FROM overrides)",
            (grenze,))]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            for t in ("stage_log", "filter_results", "decisions", "evaluations", "lots"):
                self.execute(f"DELETE FROM {t} WHERE lot_id IN ({q})", chunk)
        return len(ids)
