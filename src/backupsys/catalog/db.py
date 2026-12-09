"""Catalogo locale (SQLite): storico delle esecuzioni, esiti per destinazione, errori."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from backupsys import appdirs

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    job_name TEXT NOT NULL,
    run_ts TEXT NOT NULL,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    files_scanned INTEGER DEFAULT 0,
    bytes_scanned INTEGER DEFAULT 0,
    message TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id, started_at);
CREATE TABLE IF NOT EXISTS run_dests (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    dest_id TEXT NOT NULL,
    dest_name TEXT NOT NULL,
    status TEXT NOT NULL,
    copied INTEGER DEFAULT 0,
    versioned INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0,
    linked INTEGER DEFAULT 0,
    removed INTEGER DEFAULT 0,
    bytes INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0,
    pruned_versions INTEGER DEFAULT 0,
    pruned_bytes INTEGER DEFAULT 0,
    message TEXT DEFAULT '',
    PRIMARY KEY (run_id, dest_id)
);
CREATE TABLE IF NOT EXISTS run_errors (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    dest_id TEXT,
    path TEXT NOT NULL,
    error TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS verifies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    dest_id TEXT NOT NULL,
    job_name TEXT NOT NULL,
    dest_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    checked INTEGER DEFAULT 0,
    corrupted INTEGER DEFAULT 0,
    missing INTEGER DEFAULT 0,
    unverifiable INTEGER DEFAULT 0,
    message TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS verify_issues (
    verify_id INTEGER NOT NULL REFERENCES verifies(id),
    path TEXT NOT NULL,
    issue TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dest_usage (
    dest_id TEXT PRIMARY KEY,
    backup_bytes INTEGER NOT NULL,
    versions_bytes INTEGER NOT NULL,
    measured_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dest_state (
    job_id TEXT NOT NULL,
    dest_id TEXT NOT NULL,
    last_success_at TEXT,
    PRIMARY KEY (job_id, dest_id)
);
"""

#: Esiti possibili.
OK = "ok"
WARNING = "warning"  # completato con errori su alcuni file
FAILED = "failed"
SKIPPED = "skipped"  # destinazione non disponibile
PAUSED = "paused"  # guard anti-ransomware: serve conferma
RUNNING = "running"
CANCELLED = "cancelled"


@dataclass
class RunRow:
    id: int
    job_id: str
    job_name: str
    run_ts: str
    trigger: str
    started_at: str
    finished_at: str | None
    status: str
    files_scanned: int
    bytes_scanned: int
    message: str


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Catalog:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or appdirs.data_dir() / "catalog.sqlite"
        self._lock = threading.RLock()
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)
            # un'esecuzione rimasta "running" dopo un crash/spegnimento viene marcata come interrotta
            c.execute(
                "UPDATE runs SET status=?, message='Interrotta (programma chiuso o PC spento)' WHERE status=?",
                (CANCELLED, RUNNING),
            )
            c.execute("UPDATE verifies SET status=?, message='Interrotta' WHERE status=?", (CANCELLED, RUNNING))

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """Aggiorna i cataloghi creati da versioni precedenti (colonne aggiunte dopo)."""
        cols = {r["name"] for r in c.execute("PRAGMA table_info(run_dests)")}
        for col in ("linked", "removed"):
            if col not in cols:
                c.execute(f"ALTER TABLE run_dests ADD COLUMN {col} INTEGER DEFAULT 0")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                yield conn
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------ scrittura
    def start_run(self, job_id: str, job_name: str, run_ts: str, trigger: str) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO runs(job_id, job_name, run_ts, trigger, started_at, status) VALUES (?,?,?,?,?,?)",
                (job_id, job_name, run_ts, trigger, _now(), RUNNING),
            )
            return int(cur.lastrowid or 0)

    def finish_run(self, run_id: int, status: str, files: int, nbytes: int, message: str = "") -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE runs SET finished_at=?, status=?, files_scanned=?, bytes_scanned=?, message=? WHERE id=?",
                (_now(), status, files, nbytes, message, run_id),
            )

    def record_dest(self, run_id: int, dest_id: str, dest_name: str, **fields: Any) -> None:
        cols = ["run_id", "dest_id", "dest_name", *fields]
        with self._conn() as c:
            c.execute(
                f"INSERT OR REPLACE INTO run_dests({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                (run_id, dest_id, dest_name, *fields.values()),
            )

    def record_errors(self, run_id: int, dest_id: str | None, errors: list[tuple[str, str]]) -> None:
        if not errors:
            return
        with self._conn() as c:
            c.executemany(
                "INSERT INTO run_errors(run_id, dest_id, path, error) VALUES (?,?,?,?)",
                [(run_id, dest_id, p, e) for p, e in errors[:5000]],
            )

    def mark_success(self, job_id: str, dest_id: str, when: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO dest_state(job_id, dest_id, last_success_at) VALUES (?,?,?) "
                "ON CONFLICT(job_id, dest_id) DO UPDATE SET last_success_at=excluded.last_success_at",
                (job_id, dest_id, when or _now()),
            )

    # ------------------------------------------------------------------ lettura
    def runs(self, job_id: str | None = None, limit: int = 100) -> list[RunRow]:
        with self._conn() as c:
            if job_id:
                rows = c.execute(
                    "SELECT * FROM runs WHERE job_id=? ORDER BY id DESC LIMIT ?", (job_id, limit)
                ).fetchall()
            else:
                rows = c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [RunRow(**dict(r)) for r in rows]

    def run(self, run_id: int) -> RunRow | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            return RunRow(**dict(r)) if r else None

    def run_dests(self, run_id: int) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM run_dests WHERE run_id=?", (run_id,))]

    def run_errors(self, run_id: int, limit: int = 1000) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM run_errors WHERE run_id=? LIMIT ?", (run_id, limit))]

    def last_run(self, job_id: str) -> RunRow | None:
        rs = self.runs(job_id, limit=1)
        return rs[0] if rs else None

    def last_started_at(self, job_id: str) -> datetime | None:
        """Ultimo avvio (esclusi i job in pausa): base per calcolare la prossima esecuzione."""
        with self._conn() as c:
            r = c.execute(
                "SELECT started_at FROM runs WHERE job_id=? AND trigger NOT IN ('connect', 'verify') "
                "ORDER BY id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            return datetime.fromisoformat(r["started_at"]) if r else None

    def first_run_at(self, job_id: str) -> datetime | None:
        with self._conn() as c:
            r = c.execute("SELECT MIN(started_at) AS t FROM runs WHERE job_id=?", (job_id,)).fetchone()
            return datetime.fromisoformat(r["t"]) if r and r["t"] else None

    def last_success(self, job_id: str, dest_id: str) -> datetime | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT last_success_at FROM dest_state WHERE job_id=? AND dest_id=?", (job_id, dest_id)
            ).fetchone()
            return datetime.fromisoformat(r["last_success_at"]) if r and r["last_success_at"] else None

    # ------------------------------------------------------------------ verifiche di integrità
    def start_verify(self, job_id: str, dest_id: str, job_name: str, dest_name: str) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO verifies(job_id, dest_id, job_name, dest_name, started_at, status) VALUES (?,?,?,?,?,?)",
                (job_id, dest_id, job_name, dest_name, _now(), RUNNING),
            )
            return int(cur.lastrowid or 0)

    def finish_verify(
        self,
        verify_id: int,
        status: str,
        checked: int,
        corrupted: list[str],
        missing: list[str],
        unverifiable: int,
        message: str = "",
    ) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE verifies SET finished_at=?, status=?, checked=?, corrupted=?, missing=?, unverifiable=?, "
                "message=? WHERE id=?",
                (_now(), status, checked, len(corrupted), len(missing), unverifiable, message, verify_id),
            )
            c.executemany(
                "INSERT INTO verify_issues(verify_id, path, issue) VALUES (?,?,?)",
                [(verify_id, p, "corrotto") for p in corrupted[:5000]]
                + [(verify_id, p, "mancante") for p in missing[:5000]],
            )

    def verifies(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM verifies ORDER BY id DESC LIMIT ?", (limit,))]

    def verify_issues(self, verify_id: int) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM verify_issues WHERE verify_id=?", (verify_id,))]

    def last_verify_at(self, job_id: str, dest_id: str) -> datetime | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT started_at FROM verifies WHERE job_id=? AND dest_id=? ORDER BY id DESC LIMIT 1",
                (job_id, dest_id),
            ).fetchone()
            return datetime.fromisoformat(r["started_at"]) if r else None

    # ------------------------------------------------------------------ occupazione dei dischi
    def record_usage(self, dest_id: str, backup_bytes: int, versions_bytes: int) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO dest_usage(dest_id, backup_bytes, versions_bytes, measured_at) "
                "VALUES (?,?,?,?)",
                (dest_id, backup_bytes, versions_bytes, _now()),
            )

    def usage(self, dest_id: str) -> tuple[int, int, datetime] | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM dest_usage WHERE dest_id=?", (dest_id,)).fetchone()
            if r is None:
                return None
            return int(r["backup_bytes"]), int(r["versions_bytes"]), datetime.fromisoformat(r["measured_at"])
