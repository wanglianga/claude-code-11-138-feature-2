"""SQLite 持久层（WAL 模式）：作业状态、计划、限额与进度均落盘，
进程重开后可按持久状态恢复。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    archive_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    status TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'draft',
    selected_seqs TEXT NOT NULL DEFAULT '[]',
    decisions TEXT NOT NULL DEFAULT '{}',
    plan_json TEXT NOT NULL DEFAULT 'null',
    limits_json TEXT NOT NULL DEFAULT 'null',
    progress_json TEXT NOT NULL DEFAULT '{}',
    message TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    fail_inject_after INTEGER,
    fail_recovery INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    ts REAL NOT NULL,
    phase TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def execute(self, sql: str, params: tuple = ()):
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def add_event(self, job_id: str, phase: str, level: str, message: str) -> None:
        self.execute(
            "INSERT INTO job_events(job_id, ts, phase, level, message) VALUES (?,?,?,?,?)",
            (job_id, time.time(), phase, level, message),
        )

    def events(self, job_id: str) -> list[dict]:
        rows = self.query(
            "SELECT * FROM job_events WHERE job_id=? ORDER BY id", (job_id,)
        )
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def row_to_job(row: sqlite3.Row) -> dict:
    d = dict(row)
    for key in ("selected_seqs", "decisions", "plan_json", "limits_json", "progress_json"):
        d[key] = json.loads(d[key]) if d[key] else ({} if key in ("decisions", "progress_json") else None)
    d["cancel_requested"] = bool(d["cancel_requested"])
    d["fail_recovery"] = bool(d["fail_recovery"])
    return d
