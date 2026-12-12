"""SQLite persistence: accounts, calendars, event cache, runs, audit."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .model import Calendar

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY, provider TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'ok', last_error TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calendars (
  id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id),
  provider_cal_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', access_role TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'both', enabled INTEGER NOT NULL DEFAULT 1,
  skip_all_day INTEGER NOT NULL DEFAULT 1, trust_all_events INTEGER NOT NULL DEFAULT 0,
  label TEXT NOT NULL DEFAULT '', color TEXT NOT NULL DEFAULT '',
  sync_token TEXT, last_synced_at TEXT, last_error TEXT,
  UNIQUE(account_id, provider_cal_id));
CREATE TABLE IF NOT EXISTS events (
  calendar_id INTEGER NOT NULL, event_id TEXT NOT NULL, raw TEXT NOT NULL,
  PRIMARY KEY (calendar_id, event_id));
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, dry_run INTEGER NOT NULL,
  planned TEXT, applied INTEGER DEFAULT 0, errors TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, run_id INTEGER, at TEXT NOT NULL, action TEXT, calendar_id INTEGER,
  event_id TEXT, source TEXT, result TEXT);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._migrate()
        if self.get_setting("install_id") is None:
            self.set_setting("install_id", str(uuid.uuid4()))
        if self.get_setting("dry_run") is None:
            self.set_setting("dry_run", "1")

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(calendars)")}
        if "label" not in cols:
            self.db.execute("ALTER TABLE calendars ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        if "color" not in cols:
            self.db.execute("ALTER TABLE calendars ADD COLUMN color TEXT NOT NULL DEFAULT ''")

    # settings ---------------------------------------------------------
    def get_setting(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    @property
    def install_id(self) -> str:
        return self.get_setting("install_id")

    @property
    def dry_run(self) -> bool:
        return self.get_setting("dry_run") != "0"

    # accounts ---------------------------------------------------------
    def upsert_account(self, provider: str, email: str) -> int:
        self.db.execute("INSERT INTO accounts(provider,email,created_at) VALUES(?,?,?) ON CONFLICT(email) DO UPDATE SET status='ok', last_error=NULL",
                        (provider, email, utcnow()))
        return self.db.execute("SELECT id FROM accounts WHERE email=?", (email,)).fetchone()["id"]

    def accounts(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM accounts ORDER BY id").fetchall()

    def set_account_status(self, account_id: int, status: str, error: str | None = None) -> None:
        self.db.execute("UPDATE accounts SET status=?, last_error=? WHERE id=?", (status, error, account_id))

    # calendars --------------------------------------------------------
    def add_calendar(self, account_id: int, provider_cal_id: str, name: str, access_role: str, *,
                     role: str = "both", enabled: bool = True, trust_all_events: bool = False) -> int:
        self.db.execute(
            "INSERT INTO calendars(account_id,provider_cal_id,name,access_role,role,enabled,trust_all_events) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(account_id,provider_cal_id) DO UPDATE SET name=excluded.name, access_role=excluded.access_role",
            (account_id, provider_cal_id, name, access_role, role, int(enabled), int(trust_all_events)))
        return self.db.execute("SELECT id FROM calendars WHERE account_id=? AND provider_cal_id=?", (account_id, provider_cal_id)).fetchone()["id"]

    def calendar_rows(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT c.*, a.email AS account_email FROM calendars c JOIN accounts a ON a.id=c.account_id ORDER BY c.id").fetchall()

    def calendars(self) -> list[Calendar]:
        return [Calendar(id=r["id"], account_id=r["account_id"], provider_cal_id=r["provider_cal_id"], name=r["name"],
                         access_role=r["access_role"], role=r["role"], enabled=bool(r["enabled"]),
                         skip_all_day=bool(r["skip_all_day"]), trust_all_events=bool(r["trust_all_events"]),
                         account_email=r["account_email"] or "", label=r["label"] or "",
                         color=r["color"] or "")
                for r in self.calendar_rows()]

    def update_calendar(self, cal_id: int, **fields) -> None:
        allowed = {"name", "access_role", "role", "enabled", "skip_all_day", "trust_all_events", "label", "color", "sync_token", "last_synced_at", "last_error"}
        assert set(fields) <= allowed, fields
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE calendars SET {cols} WHERE id=?", (*fields.values(), cal_id))

    def remove_calendar(self, cal_id: int) -> None:
        self.db.execute("DELETE FROM events WHERE calendar_id=?", (cal_id,))
        self.db.execute("DELETE FROM calendars WHERE id=?", (cal_id,))

    # event cache ------------------------------------------------------
    def upsert_events(self, cal_id: int, events: list[dict]) -> None:
        self.db.executemany("INSERT INTO events(calendar_id,event_id,raw) VALUES(?,?,?) ON CONFLICT(calendar_id,event_id) DO UPDATE SET raw=excluded.raw",
                            [(cal_id, e["id"], json.dumps(e)) for e in events])

    def clear_events(self, cal_id: int) -> None:
        self.db.execute("DELETE FROM events WHERE calendar_id=?", (cal_id,))

    def events_by_calendar(self) -> dict[int, list[dict]]:
        out: dict[int, list[dict]] = {}
        for r in self.db.execute("SELECT calendar_id, raw FROM events"):
            out.setdefault(r["calendar_id"], []).append(json.loads(r["raw"]))
        return out

    def get_event(self, cal_id: int, event_id: str) -> dict | None:
        r = self.db.execute("SELECT raw FROM events WHERE calendar_id=? AND event_id=?", (cal_id, event_id)).fetchone()
        return json.loads(r["raw"]) if r else None

    # runs / audit -----------------------------------------------------
    def start_run(self, dry_run: bool) -> int:
        cur = self.db.execute("INSERT INTO runs(started_at,dry_run,status) VALUES(?,?,'running')", (utcnow(), int(dry_run)))
        return cur.lastrowid

    def finish_run(self, run_id: int, *, planned: dict | None, applied: int, errors: list[str], status: str, log: list[dict]) -> None:
        self.db.execute("UPDATE runs SET finished_at=?, planned=?, applied=?, errors=?, status=? WHERE id=?",
                        (utcnow(), json.dumps(planned), applied, json.dumps(errors), status, run_id))
        now = utcnow()
        self.db.executemany("INSERT INTO audit(run_id,at,action,calendar_id,event_id,source,result) VALUES(?,?,?,?,?,?,?)",
                            [(run_id, now, e["action"], e["calendar_id"], e["event_id"], e.get("source"), e["result"]) for e in log])

    def recent_runs(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def recent_audit(self, limit: int = 200) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
