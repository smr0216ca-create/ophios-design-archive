# -*- coding: utf-8 -*-
"""Ophios 情绪系统 Phase 2 · 阶段 2：真实 SQLite 存储绑定（本地/测试库）。

与 emotion.py 纯函数模块分离。只操作调用方给定的数据库路径；不读取或写入线上
/opt/ophios/ophios.db，不注册任何聊天入口，不修改表结构（复用既有 state(k,v)）。
"""
import sqlite3
import time

import emotion


def connect_db(db_path, timeout=10.0, busy_timeout_ms=10000):
    con = sqlite3.connect(db_path, timeout=timeout, isolation_level=None)
    con.execute("PRAGMA busy_timeout=%d" % int(busy_timeout_ms))
    return con


def state_get(conn, k):
    row = conn.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
    return row[0] if row else None


def state_set(conn, k, v):
    """同一连接上的 upsert；绝不另开连接。"""
    conn.execute(
        "INSERT INTO state(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (k, v))


def begin_immediate(conn):
    conn.execute("BEGIN IMMEDIATE")


def persist_emotions_tx(conn, items, tombs, seq, log_event=None):
    """三 key 原子写入：同一连接、BEGIN IMMEDIATE、同一事务。

    seq 为 None 时不写 emotion_seq（保持缺失，不补写）。
    任意写入/提交失败 → ROLLBACK；ROLLBACK 失败单独记录 rollback_failed。
    """
    import json
    owned = not getattr(conn, "in_transaction", False)
    if owned:
        begin_immediate(conn)
    try:
        state_set(conn, "emotions",
                  json.dumps(list(items.values()) if isinstance(items, dict) else list(items),
                             ensure_ascii=False, sort_keys=True))
        state_set(conn, "emotion_tombstones",
                  json.dumps(tombs, ensure_ascii=False, sort_keys=True))
        if seq is not None:
            state_set(conn, "emotion_seq", str(seq))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            if log_event is not None:
                log_event("rollback_failed")
        raise


class SQLiteEmotionStore:
    """一次 update_emotions 调用独占一个连接，两把锁读取与写入都走它。"""

    def __init__(self, db_path, timeout=10.0, busy_timeout_ms=10000, conn=None):
        self._own_conn = conn is None
        self.conn = conn if conn is not None else connect_db(db_path, timeout, busy_timeout_ms)
        if busy_timeout_ms is not None:
            try:
                self.conn.execute("PRAGMA busy_timeout=%d" % int(busy_timeout_ms))
            except Exception:
                pass

    def get(self, k):
        return state_get(self.conn, k)

    def begin(self):
        begin_immediate(self.conn)

    def write(self, items, tombs, seq):
        import json
        state_set(self.conn, "emotions",
                  json.dumps(list(items.values()) if isinstance(items, dict) else list(items),
                             ensure_ascii=False, sort_keys=True))
        state_set(self.conn, "emotion_tombstones",
                  json.dumps(tombs, ensure_ascii=False, sort_keys=True))
        if seq is not None:
            state_set(self.conn, "emotion_seq", str(seq))

    def commit(self):
        self.conn.execute("COMMIT")

    def rollback(self):
        self.conn.execute("ROLLBACK")

    def close(self):
        if self._own_conn:
            try:
                self.conn.close()
            except Exception:
                pass


def update_emotions_sqlite(db_path, msg_key, model_caller, lock=None,
                           now_fn=time.time, monotonic_fn=time.monotonic,
                           timeout=10.0, busy_timeout_ms=10000):
    """阶段 2 存储绑定入口：真实 SQLite + 同一连接两把锁 + BEGIN IMMEDIATE。

    连接/首读失败等未预期异常返回 ERROR；BEGIN/写/COMMIT 失败回滚并返回 TX_FAILED。
    """
    store = None
    try:
        store = SQLiteEmotionStore(db_path, timeout=timeout, busy_timeout_ms=busy_timeout_ms)
        return emotion.update_emotions(msg_key, model_caller, lock=lock,
                                       now_fn=now_fn, monotonic_fn=monotonic_fn,
                                       store=store)
    except Exception:
        emotion.log_event("unexpected_exception")
        return {"status": "ERROR"}
    finally:
        if store is not None:
            store.close()
