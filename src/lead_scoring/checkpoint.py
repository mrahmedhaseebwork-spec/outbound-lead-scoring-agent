"""SQLite state: run checkpoints, approvals, spend, CRM ledger.

One file holds everything a crashed or restarted run needs:

* ``runs`` / ``results`` — each scored company is saved as soon as it is done,
  so a resumed run only scores what is left.
* ``approvals`` — Telegram approval requests and their decisions.
* ``spend`` — paid lookups, for the daily budget.
* ``crm_ledger`` — last fingerprint pushed to the CRM per company.
* ``kv`` — small values such as the Telegram update offset.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lead_scoring.models import Score

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    input_hash  TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    status      TEXT NOT NULL,          -- running | completed
    started_at  TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS results (
    run_id       TEXT NOT NULL,
    company_id   TEXT NOT NULL,
    score_json   TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (run_id, company_id)
);

CREATE TABLE IF NOT EXISTS approvals (
    key         TEXT PRIMARY KEY,
    short_id    TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    amount_usd  REAL NOT NULL,
    status      TEXT NOT NULL,          -- pending | approved | rejected | timeout
    channel     TEXT NOT NULL,
    chat_id     TEXT,
    message_id  INTEGER,
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  TEXT
);

CREATE TABLE IF NOT EXISTS spend (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        TEXT NOT NULL,
    run_id     TEXT NOT NULL,
    source     TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_ledger (
    company_id  TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    pushed_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class StateStore:
    """Thin, transactional wrapper over the SQLite state file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- runs and checkpoints --------------------------------------------

    def start_or_resume(
        self, input_hash: str, config_hash: str, *, resume: bool = True
    ) -> tuple[str, bool]:
        """Return ``(run_id, resumed)``.

        Resumes the latest unfinished run for the same input and config, unless
        ``resume`` is False. A changed input file or config always starts fresh,
        because old partial results would not be comparable.
        """
        if resume:
            row = self.conn.execute(
                """SELECT run_id FROM runs WHERE status = 'running'
                   AND input_hash = ? AND config_hash = ?
                   ORDER BY started_at DESC LIMIT 1""",
                (input_hash, config_hash),
            ).fetchone()
            if row:
                return str(row["run_id"]), True
        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO runs (run_id, input_hash, config_hash, status, started_at) "
                "VALUES (?, ?, ?, 'running', ?)",
                (run_id, input_hash, config_hash, now_iso()),
            )
        return run_id, False

    def save_result(self, run_id: str, score: Score) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO results (run_id, company_id, score_json, completed_at) "
                "VALUES (?, ?, ?, ?)",
                (run_id, score.company_id, score.model_dump_json(), now_iso()),
            )

    def completed_ids(self, run_id: str) -> set[str]:
        rows = self.conn.execute("SELECT company_id FROM results WHERE run_id = ?", (run_id,))
        return {str(r["company_id"]) for r in rows}

    def load_results(self, run_id: str) -> list[Score]:
        rows = self.conn.execute(
            "SELECT score_json FROM results WHERE run_id = ? ORDER BY company_id", (run_id,)
        )
        return [Score.model_validate_json(r["score_json"]) for r in rows]

    def finish_run(self, run_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE runs SET status = 'completed', finished_at = ? WHERE run_id = ?",
                (now_iso(), run_id),
            )

    def runs(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT r.*, (SELECT COUNT(*) FROM results x WHERE x.run_id = r.run_id) AS scored
               FROM runs r ORDER BY started_at DESC LIMIT ?""",
            (limit,),
        )
        return [dict(r) for r in rows]

    # ---- approvals ---------------------------------------------------------

    def get_approval(self, key: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM approvals WHERE key = ?", (key,)).fetchone()
        return dict(row) if row else None

    def get_approval_by_short_id(self, short_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM approvals WHERE short_id = ?", (short_id,)
        ).fetchone()
        return dict(row) if row else None

    def create_approval(
        self, key: str, short_id: str, title: str, amount_usd: float, channel: str
    ) -> dict[str, Any]:
        with self._lock, self.conn:
            self.conn.execute(
                """INSERT OR IGNORE INTO approvals
                   (key, short_id, title, amount_usd, status, channel, created_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?)""",
                (key, short_id, title, amount_usd, channel, now_iso()),
            )
        found = self.get_approval(key)
        assert found is not None
        return found

    def set_approval_message(self, key: str, chat_id: str, message_id: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE approvals SET chat_id = ?, message_id = ? WHERE key = ?",
                (chat_id, message_id, key),
            )

    def resolve_approval(self, key: str, status: str, decided_by: str) -> None:
        """Record a decision. A decided request is never overwritten."""
        with self._lock, self.conn:
            self.conn.execute(
                """UPDATE approvals SET status = ?, decided_at = ?, decided_by = ?
                   WHERE key = ? AND status = 'pending'""",
                (status, now_iso(), decided_by, key),
            )

    def approvals(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC", (status,)
            )
        else:
            rows = self.conn.execute("SELECT * FROM approvals ORDER BY created_at DESC")
        return [dict(r) for r in rows]

    # ---- spend ---------------------------------------------------------------

    def record_spend(self, run_id: str, source: str, amount_usd: float) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO spend (day, run_id, source, amount_usd, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (date.today().isoformat(), run_id, source, amount_usd, now_iso()),
            )

    def spent_on(self, day: date) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(amount_usd), 0) FROM spend WHERE day = ?", (day.isoformat(),)
        ).fetchone()
        return float(row[0])

    # ---- CRM ledger ----------------------------------------------------------

    def get_fingerprints(self, company_ids: list[str]) -> dict[str, str]:
        if not company_ids:
            return {}
        marks = ",".join("?" for _ in company_ids)
        rows = self.conn.execute(
            f"SELECT company_id, fingerprint FROM crm_ledger WHERE company_id IN ({marks})",
            company_ids,
        )
        return {str(r["company_id"]): str(r["fingerprint"]) for r in rows}

    def set_fingerprints(self, items: dict[str, str]) -> None:
        with self._lock, self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO crm_ledger (company_id, fingerprint, pushed_at) "
                "VALUES (?, ?, ?)",
                [(cid, fp, now_iso()) for cid, fp in items.items()],
            )

    # ---- key/value -----------------------------------------------------------

    def get_value(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_value(self, key: str, value: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))


def file_hash(path: str | Path) -> str:
    """Short content hash of a file, used to tie checkpoints to one input list."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
