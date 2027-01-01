# -*- coding: utf-8 -*-
"""跨进程共享的 fail-closed Token 预算账本；只使用调用方显式提供的隔离路径。"""
from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from typing import Optional

DEFAULT_DAILY_LIMIT = 50_000


class BudgetError(RuntimeError):
    """预算不可安全判定；调用方必须拒绝模型请求。"""


@dataclass(frozen=True)
class Reservation:
    request_id: str
    day_key: str
    reserved_tokens: int


class BudgetLedger:
    def __init__(self, db_path: str, daily_limit: int = DEFAULT_DAILY_LIMIT,
                 busy_timeout_ms: int = 10_000):
        if not db_path:
            raise ValueError("db_path_required")
        if type(daily_limit) is not int or daily_limit <= 0:
            raise ValueError("invalid_daily_limit")
        self.db_path = db_path
        self.daily_limit = daily_limit
        self.busy_timeout_ms = int(busy_timeout_ms)
        self._initialize()

    def _connect(self):
        con = sqlite3.connect(self.db_path, timeout=self.busy_timeout_ms / 1000,
                              isolation_level=None)
        con.execute("PRAGMA busy_timeout=%d" % self.busy_timeout_ms)
        return con

    def _initialize(self):
        con = self._connect()
        try:
            con.execute("""
                CREATE TABLE IF NOT EXISTS budget_requests (
                    request_id TEXT PRIMARY KEY,
                    day_key TEXT NOT NULL,
                    reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens > 0),
                    actual_tokens INTEGER,
                    state TEXT NOT NULL CHECK(state IN ('reserved','settled','unknown')),
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    settled_at TEXT
                )
            """)
            con.execute("""
                CREATE INDEX IF NOT EXISTS idx_budget_requests_day
                ON budget_requests(day_key, state)
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS budget_days (
                    day_key TEXT PRIMARY KEY,
                    blocked INTEGER NOT NULL DEFAULT 0 CHECK(blocked IN (0,1)),
                    block_reason TEXT
                )
            """)
        finally:
            con.close()

    @staticmethod
    def _validate_day(day_key):
        if not isinstance(day_key, str) or len(day_key) != 10:
            raise BudgetError("invalid_day_key")
        if day_key[4:5] != "-" or day_key[7:8] != "-":
            raise BudgetError("invalid_day_key")

    @staticmethod
    def _validate_tokens(tokens):
        if type(tokens) is not int or tokens <= 0:
            raise BudgetError("invalid_token_amount")

    def reserve(self, day_key: str, reserved_tokens: int) -> Reservation:
        self._validate_day(day_key)
        self._validate_tokens(reserved_tokens)
        request_id = uuid.uuid4().hex
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT blocked FROM budget_days WHERE day_key=?", (day_key,)
            ).fetchone()
            if row and row[0]:
                raise BudgetError("budget_day_blocked")
            used = con.execute("""
                SELECT COALESCE(SUM(
                    CASE WHEN state='settled' THEN actual_tokens
                         ELSE reserved_tokens END
                ),0) FROM budget_requests WHERE day_key=?
            """, (day_key,)).fetchone()[0]
            if used + reserved_tokens > self.daily_limit:
                raise BudgetError("budget_exhausted")
            con.execute(
                "INSERT INTO budget_requests(request_id,day_key,reserved_tokens,state) "
                "VALUES(?,?,?,'reserved')",
                (request_id, day_key, reserved_tokens))
            con.execute("COMMIT")
            return Reservation(request_id, day_key, reserved_tokens)
        except sqlite3.IntegrityError as exc:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except Exception:
                    pass
            raise BudgetError("request_id_conflict") from exc
        except Exception:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            con.close()

    def _finish(self, request_id: str, state: str,
                actual_tokens: Optional[int] = None) -> bool:
        if not isinstance(request_id, str) or not request_id:
            raise BudgetError("invalid_request_id")
        if state == "settled":
            if type(actual_tokens) is not int or actual_tokens < 0:
                raise BudgetError("invalid_actual_tokens")
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT day_key,reserved_tokens,state FROM budget_requests "
                "WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise BudgetError("reservation_not_found")
            day_key, reserved, current = row
            if current != "reserved":
                con.execute("COMMIT")
                return False
            if state == "settled":
                cur = con.execute("""
                    UPDATE budget_requests
                    SET state='settled',actual_tokens=?,settled_at=CURRENT_TIMESTAMP
                    WHERE request_id=? AND state='reserved'
                """, (actual_tokens, request_id))
            else:
                cur = con.execute("""
                    UPDATE budget_requests
                    SET state='unknown',actual_tokens=NULL,settled_at=CURRENT_TIMESTAMP
                    WHERE request_id=? AND state='reserved'
                """, (request_id,))
            if cur.rowcount != 1:
                con.execute("ROLLBACK")
                return False
            if state == "settled" and actual_tokens > reserved:
                con.execute("""
                    INSERT INTO budget_days(day_key,blocked,block_reason)
                    VALUES(?,1,'usage_overrun')
                    ON CONFLICT(day_key) DO UPDATE SET
                        blocked=1,block_reason='usage_overrun'
                """, (day_key,))
            con.execute("COMMIT")
            return True
        except Exception:
            if con.in_transaction:
                try:
                    con.execute("ROLLBACK")
                except Exception:
                    pass
            raise
        finally:
            con.close()

    def settle(self, request_id: str, actual_tokens: int) -> bool:
        return self._finish(request_id, "settled", actual_tokens)

    def mark_unknown(self, request_id: str) -> bool:
        return self._finish(request_id, "unknown")

    def used_tokens(self, day_key: str) -> int:
        self._validate_day(day_key)
        con = self._connect()
        try:
            row = con.execute("""
                SELECT COALESCE(SUM(
                    CASE WHEN state='settled' THEN actual_tokens
                         ELSE reserved_tokens END
                ),0) FROM budget_requests WHERE day_key=?
            """, (day_key,)).fetchone()
            return int(row[0])
        except Exception as exc:
            raise BudgetError("ledger_read_failed") from exc
        finally:
            con.close()

    def is_blocked(self, day_key: str) -> bool:
        self._validate_day(day_key)
        con = self._connect()
        try:
            row = con.execute("SELECT blocked FROM budget_days WHERE day_key=?",
                              (day_key,)).fetchone()
            return bool(row and row[0])
        except Exception as exc:
            raise BudgetError("ledger_read_failed") from exc
        finally:
            con.close()
