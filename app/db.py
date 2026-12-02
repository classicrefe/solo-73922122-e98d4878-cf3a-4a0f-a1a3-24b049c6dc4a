"""SQLite 持久化：池容量/初始水量配置、流水账、更正单。

约定：
- ledger 按 id 递增即流水先后顺序（同一连接 + 全局锁，单调自增），
  其中只保存“已生效的账”；更正生效前以 pending 形态存在 corrections 表，
  不影响任何查询与核账，apply 通过原地更新 ledger 行生效。
"""

from __future__ import annotations

import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    capacity INTEGER NOT NULL,
    initial_level INTEGER NOT NULL,
    CHECK (capacity >= 0 AND initial_level >= 0 AND initial_level <= capacity)
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('backfill', 'intake')),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    amount_lo INTEGER NOT NULL CHECK (amount_lo >= 0),
    amount_hi INTEGER NOT NULL CHECK (amount_hi >= amount_lo),
    measured_after INTEGER,
    lock_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (kind = 'intake' OR lock_id IS NULL),
    CHECK (kind = 'backfill' OR measured_after IS NULL)
);

CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES ledger(id),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    amount_lo INTEGER NOT NULL CHECK (amount_lo >= 0),
    amount_hi INTEGER NOT NULL CHECK (amount_hi >= amount_lo),
    measured_after INTEGER,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'applied', 'cancelled')),
    conflict_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_corrections_status ON corrections(status, id);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        # check_same_thread=False：访问由 self.lock 串行化
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ---------- meta ----------
    def get_meta(self) -> dict:
        with self.lock:
            row = self.conn.execute(
                "SELECT capacity, initial_level FROM meta WHERE id = 1"
            ).fetchone()
            return {"capacity": row["capacity"], "initial_level": row["initial_level"]}

    def ensure_meta(self, capacity: int, initial_level: int) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO meta(id, capacity, initial_level) "
                "VALUES (1, ?, ?)",
                (capacity, initial_level),
            )
            self.conn.commit()

    def reset(self, capacity: int, initial_level: int) -> None:
        """演示用清空重开（POST /admin/reset）。"""
        with self.lock:
            self.conn.execute("DELETE FROM corrections")
            self.conn.execute("DELETE FROM ledger")
            # 重置自增序列，保证演示重置后流水 id 从 1 开始
            self.conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN "
                "('ledger', 'corrections')"
            )
            self.conn.execute(
                "INSERT INTO meta(id, capacity, initial_level) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET capacity=excluded.capacity, "
                "initial_level=excluded.initial_level",
                (capacity, initial_level),
            )
            self.conn.commit()

    # ---------- ledger ----------
    def add_entry(
        self,
        kind: str,
        direction: str,
        amount_lo: int,
        amount_hi: int,
        measured_after: int | None,
        lock_id: int | None = None,
    ) -> int:
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO ledger(kind, direction, amount_lo, amount_hi, "
                "measured_after, lock_id) VALUES (?, ?, ?, ?, ?, ?)",
                (kind, direction, amount_lo, amount_hi, measured_after, lock_id),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def list_entries(self) -> list[sqlite3.Row]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM ledger ORDER BY id ASC"
            ).fetchall()
            return list(rows)

    def get_entry(self, entry_id: int) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM ledger WHERE id = ?", (entry_id,)
            ).fetchone()

    def next_entry_id(self) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM ledger"
            ).fetchone()
            return int(row["next_id"])

    def apply_correction(
        self,
        entry_id: int,
        direction: str,
        amount_lo: int,
        amount_hi: int,
        measured_after: int | None,
        correction_id: int,
    ) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE ledger SET direction=?, amount_lo=?, amount_hi=?, "
                "measured_after=? WHERE id=?",
                (direction, amount_lo, amount_hi, measured_after, entry_id),
            )
            self.conn.execute(
                "UPDATE corrections SET status='applied', "
                "applied_at=datetime('now'), conflict_json=NULL WHERE id=?",
                (correction_id,),
            )
            self.conn.commit()

    # ---------- corrections ----------
    def add_correction(
        self,
        entry_id: int,
        direction: str,
        amount_lo: int,
        amount_hi: int,
        measured_after: int | None,
        conflict_json: str | None,
    ) -> int:
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO corrections(entry_id, direction, amount_lo, "
                "amount_hi, measured_after, conflict_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (entry_id, direction, amount_lo, amount_hi, measured_after,
                 conflict_json),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def get_correction(self, correction_id: int) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM corrections WHERE id = ?", (correction_id,)
            ).fetchone()

    def list_corrections(self, status: str | None = None) -> list[sqlite3.Row]:
        with self.lock:
            if status:
                rows = self.conn.execute(
                    "SELECT * FROM corrections WHERE status=? ORDER BY id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM corrections ORDER BY id ASC"
                ).fetchall()
            return list(rows)

    def cancel_correction(self, correction_id: int) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE corrections SET status='cancelled' WHERE id=? "
                "AND status='pending'",
                (correction_id,),
            )
            self.conn.commit()


def db_path_from_env() -> str:
    return os.getenv("DB_PATH", "/data/waterhall.db")
