# -*- coding: utf-8 -*-
"""阶段 2：真实 SQLite 三 key 原子事务、故障注入、并发隔离与 T128。"""
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import emotion as E
import emotion_store as ES

NOW = 1_800_000_000
LOGS = []


@pytest.fixture(autouse=True)
def _logs():
    LOGS.clear()
    E.set_log_sink(LOGS.append)
    yield LOGS
    E.set_log_sink(None)


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "emotion_test.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE state(k TEXT PRIMARY KEY, v TEXT)")
    con.commit()
    con.close()
    return str(p)


def put_state(db, **kv):
    con = sqlite3.connect(db)
    for k, v in kv.items():
        con.execute("INSERT INTO state(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    con.commit()
    con.close()


def read_state(db):
    con = sqlite3.connect(db)
    rows = dict(con.execute("SELECT k,v FROM state").fetchall())
    con.close()
    return rows


def load(db, key):
    raw = read_state(db).get(key)
    return None if raw is None else json.loads(raw)


def em(**kw):
    e = {"id": "evt_0000", "rev": 1, "kind": "joy", "valence": 0.5, "intensity": 2,
         "confidence": 0.8, "cause": "因为被回应", "evidence": ["m0"],
         "recent_msgs": ["m0"], "status": "active", "raised": False, "raise_count": 0,
         "source": "model", "since_ts": NOW - 10, "last_ts": NOW - 10,
         "last_decay_ts": NOW - 10, "decay_source": "decay_v1"}
    e.update(kw)
    return e


def add_new(cause="新事"):
    return {"op": "add_new", "kind": "joy", "valence": 0.5, "confidence": 0.8, "cause": cause}


def act(op, tid="evt_0000"):
    return {"op": op, "target_id": tid}


def caller(acts):
    def f(inputs, timeout=None):
        return acts
    return f


def run_sql(db, acts, msg_key="m1", lock=None, **kw):
    return ES.update_emotions_sqlite(db, msg_key, caller(acts), lock=lock or threading.Lock(),
                                     now_fn=lambda: NOW, monotonic_fn=lambda: 0.0, **kw)


class WrapConn:
    def __init__(self, conn, fail_commit=False, fail_rollback=False):
        self._c = conn
        self.fail_commit = fail_commit
        self.fail_rollback = fail_rollback
        self.rollback_calls = 0
        self.commit_calls = 0

    def execute(self, sql, *a, **k):
        u = sql.strip().upper()
        if u == "COMMIT":
            self.commit_calls += 1
            if self.fail_commit:
                raise sqlite3.OperationalError("injected commit failure")
        if u == "ROLLBACK":
            self.rollback_calls += 1
            if self.fail_rollback:
                raise sqlite3.OperationalError("injected rollback failure")
        return self._c.execute(sql, *a, **k)

    def close(self):
        self._c.close()


def run_store(store, acts, msg_key="m1"):
    return E.update_emotions(msg_key, caller(acts), lock=threading.Lock(),
                             now_fn=lambda: NOW, monotonic_fn=lambda: 0.0, store=store)


# ----------------------------------------------------------------------
# 1. 真实 SQLite 单连接三 key 原子提交
# ----------------------------------------------------------------------
def test_db_01_single_conn_atomic_commit(db):
    put_state(db, emotion_seq="0")
    r = run_sql(db, [add_new("开心")], msg_key="m1")
    assert r["status"] == "OK"
    st = read_state(db)
    ems = json.loads(st["emotions"])
    tombs = json.loads(st["emotion_tombstones"])
    assert [e["id"] for e in ems] == ["evt_0000"]
    assert tombs == [] and st["emotion_seq"] == "1"
    assert ems[0]["evidence"] == ["m1"] and ems[0]["recent_msgs"] == ["m1"]


# ----------------------------------------------------------------------
# 2/3. 第 1/2/3 个 key 写失败，三个 key 全部保持原值
# ----------------------------------------------------------------------
@pytest.mark.parametrize("fail_key", ["emotions", "emotion_tombstones", "emotion_seq"])
def test_db_02_03_partial_write_failure_rolls_back_all(db, monkeypatch, fail_key):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False), emotion_tombstones="[]", emotion_seq="1")
    before = read_state(db)
    orig = ES.state_set

    def bad_set(conn, k, v):
        if k == fail_key:
            raise sqlite3.OperationalError("injected write failure on " + k)
        return orig(conn, k, v)

    monkeypatch.setattr(ES, "state_set", bad_set)
    r = run_sql(db, [act("strengthen"), add_new("新事")], msg_key="m1")
    assert r["status"] == "TX_FAILED"
    assert read_state(db) == before
    assert any(l.get("event") == "tx_failed" for l in LOGS)
    assert not any(l.get("event") == "rollback_failed" for l in LOGS)


# ----------------------------------------------------------------------
# 4. COMMIT 失败回滚
# ----------------------------------------------------------------------
def test_db_04_commit_failure_rolls_back(db):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False), emotion_tombstones="[]", emotion_seq="1")
    before = read_state(db)
    con = sqlite3.connect(db, isolation_level=None)
    store = ES.SQLiteEmotionStore(db, conn=WrapConn(con, fail_commit=True))
    r = run_store(store, [act("strengthen"), add_new("新事")], msg_key="m1")
    assert r["status"] == "TX_FAILED"
    assert read_state(db) == before
    # 回滚成功后连接不处于事务中
    assert not con.in_transaction
    con.close()


# ----------------------------------------------------------------------
# 5. T128：ROLLBACK 失败单独记录
# ----------------------------------------------------------------------
def test_t128_rollback_failure_logged(db):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False), emotion_tombstones="[]", emotion_seq="1")
    before = read_state(db)
    con = sqlite3.connect(db, isolation_level=None)
    store = ES.SQLiteEmotionStore(db, conn=WrapConn(con, fail_commit=True, fail_rollback=True))
    r = run_store(store, [act("strengthen")], msg_key="m1")
    assert r["status"] == "TX_FAILED" and r.get("rollback_failed") is True
    events = [l.get("event") for l in LOGS if l.get("event")]
    assert "tx_failed" in events and "rollback_failed" in events
    # 回滚失败不能伪装成普通提交失败：返回里带 rollback_failed 标记
    assert read_state(db) == before  # COMMIT 未发生，数据未变
    try:
        con.execute("ROLLBACK")
    except Exception:
        pass
    con.close()


# ----------------------------------------------------------------------
# 6. BEGIN IMMEDIATE 行为
# ----------------------------------------------------------------------
def test_db_06_begin_immediate_locks_writer(db):
    put_state(db, emotion_seq="0")
    c1 = sqlite3.connect(db, timeout=0.1, isolation_level=None)
    c2 = sqlite3.connect(db, timeout=0.05, isolation_level=None)
    c1.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        c2.execute("BEGIN IMMEDIATE")
    c1.execute("ROLLBACK")
    c2.execute("BEGIN IMMEDIATE")
    c2.execute("ROLLBACK")
    c1.close()
    c2.close()


def test_db_06b_begin_lock_timeout_maps_to_tx_failed(db):
    put_state(db, emotion_seq="0")
    c1 = sqlite3.connect(db, isolation_level=None)
    c1.execute("BEGIN IMMEDIATE")
    try:
        r = run_sql(db, [add_new("x")], msg_key="m1", timeout=0.05, busy_timeout_ms=50)
        assert r["status"] == "TX_FAILED"
        assert any(l.get("event") == "tx_failed" and l.get("stage") == "begin" for l in LOGS)
        # 未提交任何 key
        assert "emotions" not in read_state(db)
    finally:
        c1.execute("ROLLBACK")
        c1.close()


# ----------------------------------------------------------------------
# 7. 并发写入事务隔离
# ----------------------------------------------------------------------
def test_db_07_concurrent_writers_consistent(db):
    put_state(db, emotion_seq="0")
    results = []

    def worker(i):
        r = ES.update_emotions_sqlite(db, "m%d" % i, caller([add_new("并发%d" % i)]),
                                      lock=threading.Lock(),
                                      now_fn=lambda: NOW, monotonic_fn=lambda: 0.0,
                                      timeout=5.0, busy_timeout_ms=5000)
        results.append(r["status"])

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert all(s in ("OK", "STALE") for s in results)
    ems = load(db, "emotions")
    seq = int(read_state(db)["emotion_seq"])
    assert seq == len(ems)  # 每分配一个 ID seq 恰好 +1
    assert [e["id"] for e in ems] == ["evt_%04d" % i for i in range(len(ems))]
    assert seq >= 1


def test_db_07b_uncommitted_not_visible_to_reader(db):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False), emotion_tombstones="[]", emotion_seq="1")
    before = read_state(db)
    c1 = sqlite3.connect(db, isolation_level=None)
    c1.execute("BEGIN IMMEDIATE")
    ES.state_set(c1, "emotions", json.dumps([em(intensity=3)], ensure_ascii=False))
    ES.state_set(c1, "emotion_seq", "2")
    # 未提交前另一连接仍读到旧值
    assert read_state(db) == before
    c1.execute("ROLLBACK")
    assert read_state(db) == before
    c1.close()


# ----------------------------------------------------------------------
# 8. 真实读取与两把锁一致性
# ----------------------------------------------------------------------
def test_db_08_model_call_between_locks_sees_committed_change_stale(db):
    put_state(db, emotions=json.dumps([em(recent_msgs=["m0"])], ensure_ascii=False),
              emotion_tombstones="[]", emotion_seq="1")

    def model_with_concurrent_write(inputs, timeout=None):
        # 模型调用期间（第一把锁已释放、无事务）另一连接提交了改动
        c = sqlite3.connect(db)
        c.execute("UPDATE state SET v=? WHERE k='emotions'",
                  (json.dumps([em(intensity=1, recent_msgs=["m0"])], ensure_ascii=False),))
        c.commit()
        c.close()
        return [act("strengthen")]

    r = ES.update_emotions_sqlite(db, "m1", model_with_concurrent_write,
                                  lock=threading.Lock(), now_fn=lambda: NOW, monotonic_fn=lambda: 0.0)
    assert r["status"] == "STALE"
    # 第二把锁在同一连接同一事务读到最新值；STALE 动作丢弃但并发改动保留
    e = load(db, "emotions")[0]
    assert e["intensity"] == 1 and "m1" not in e["recent_msgs"]
    assert read_state(db)["emotion_seq"] == "1"


# ----------------------------------------------------------------------
# 9. 连接异常 / 锁等待超时分类
# ----------------------------------------------------------------------
def test_db_09_connect_error_returns_error(tmp_path):
    bad = str(tmp_path / "no_such_dir" / "x.db")
    r = run_sql(bad, [add_new("x")], msg_key="m1")
    assert r["status"] == "ERROR"
    assert any(l.get("event") == "unexpected_exception" for l in LOGS)


def test_db_09b_missing_table_returns_error(db):
    con = sqlite3.connect(db)
    con.execute("DROP TABLE IF EXISTS state")
    con.commit()
    con.close()
    r = run_sql(db, [add_new("x")], msg_key="m1")
    assert r["status"] == "ERROR"


# ----------------------------------------------------------------------
# 10. TX_FAILED 与 ERROR 区分
# ----------------------------------------------------------------------
def test_db_10_tx_failed_vs_error(db, monkeypatch):
    put_state(db, emotion_seq="0")
    def boom(conn, k, v):
        raise sqlite3.OperationalError("disk")
    monkeypatch.setattr(ES, "state_set", boom)
    r1 = run_sql(db, [add_new("x")], msg_key="m1")
    assert r1["status"] == "TX_FAILED"
    monkeypatch.undo()
    r2 = run_sql("/no/such/dir/x.db", [add_new("x")], msg_key="m1")
    assert r2["status"] == "ERROR"
    assert r1["status"] != r2["status"]


# ----------------------------------------------------------------------
# 四、健壮性：now_fn 异常纳入异常处理
# ----------------------------------------------------------------------
def test_now_fn_exception_returns_error_not_raise(db):
    def bad_now():
        raise RuntimeError("clock down")
    r = ES.update_emotions_sqlite(db, "m1", caller(add_new("x")), lock=threading.Lock(),
                                  now_fn=bad_now, monotonic_fn=lambda: 0.0)
    assert r["status"] == "ERROR"
    assert any(l.get("event") == "unexpected_exception" for l in LOGS)


# ----------------------------------------------------------------------
# 阶段 2 小范围修订：所有提前返回/异常路径的 ROLLBACK 失败统一 TX_FAILED
# ----------------------------------------------------------------------
class HookStore(ES.SQLiteEmotionStore):
    """真实 SQLite 连接；仅在第 N 次读取某 key 时替换返回值，用于构造第二把锁数据。"""

    def __init__(self, db, conn=None, hook=None):
        super().__init__(db, conn=conn)
        self.hook = hook
        self.reads = {}

    def get(self, k):
        v = super().get(k)
        self.reads[k] = self.reads.get(k, 0) + 1
        if self.hook is not None:
            return self.hook(k, v, self.reads[k])
        return v


def make_store(db, hook=None, fail_rollback=False):
    con = sqlite3.connect(db, isolation_level=None)
    wc = WrapConn(con, fail_rollback=fail_rollback)
    return HookStore(db, conn=wc, hook=hook), con, wc


def _rb_logs():
    return [l for l in LOGS if l.get("event") == "rollback_failed"]


def test_revision_1_second_lock_timestamp_fail_rollback_fail(db):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False),
              emotion_tombstones="[]", emotion_seq="1")
    bad = json.dumps([em(last_ts=NOW + 400)], ensure_ascii=False)

    def hook(k, v, n):
        return bad if (k == "emotions" and n == 2) else v

    store, con, wc = make_store(db, hook, fail_rollback=True)
    r = run_store(store, [], msg_key="m1")
    assert r == {"status": "TX_FAILED", "rollback_failed": True}
    assert len(_rb_logs()) == 1 and wc.rollback_calls == 1
    assert any(l.get("event") == "corrupt" for l in LOGS)
    con.close()


def test_revision_1b_timestamp_fail_rollback_ok_keeps_corrupt(db):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False),
              emotion_tombstones="[]", emotion_seq="1")
    bad = json.dumps([em(last_ts=NOW + 400)], ensure_ascii=False)
    store, con, wc = make_store(db, lambda k, v, n: bad if (k == "emotions" and n == 2) else v,
                                fail_rollback=False)
    r = run_store(store, [], msg_key="m1")
    assert r == {"status": "CORRUPT"}
    assert _rb_logs() == [] and wc.rollback_calls == 1
    con.close()


def test_revision_2_tombstone_conflict_rollback_fail(db):
    put_state(db, emotions="[]", emotion_tombstones="[]", emotion_seq="5")
    dup = json.dumps([{"id": "evt_0005", "kind": "joy", "message_keys": ["a"],
                       "cause_sig": "c", "cleared_ts": NOW - 10},
                      {"id": "evt_0005", "kind": "joy", "message_keys": ["b"],
                       "cause_sig": "c", "cleared_ts": NOW - 20}], ensure_ascii=False)

    def hook(k, v, n):
        return dup if (k == "emotion_tombstones" and n == 2) else v

    store, con, wc = make_store(db, hook, fail_rollback=True)
    r = run_store(store, [], msg_key="m1")
    assert r == {"status": "TX_FAILED", "rollback_failed": True}
    assert len(_rb_logs()) == 1 and wc.rollback_calls == 1
    assert any(l.get("reason") == "tomb_duplicate_id_conflict" for l in LOGS)
    con.close()


def test_revision_2b_tombstone_conflict_rollback_ok_keeps_validation_failed(db):
    put_state(db, emotions="[]", emotion_tombstones="[]", emotion_seq="5")
    dup = json.dumps([{"id": "evt_0005", "kind": "joy", "message_keys": ["a"],
                       "cause_sig": "c", "cleared_ts": NOW - 10},
                      {"id": "evt_0005", "kind": "joy", "message_keys": ["b"],
                       "cause_sig": "c", "cleared_ts": NOW - 20}], ensure_ascii=False)
    store, con, wc = make_store(db, lambda k, v, n: dup if (k == "emotion_tombstones" and n == 2) else v)
    r = run_store(store, [], msg_key="m1")
    assert r == {"status": "VALIDATION_FAILED"}
    assert _rb_logs() == [] and wc.rollback_calls == 1
    con.close()


def test_revision_3_assign_ids_fail_rollback_fail(db):
    put_state(db, emotions=json.dumps([em(id="evt_0005")], ensure_ascii=False),
              emotion_tombstones="[]", emotion_seq="5")
    store, con, wc = make_store(db, None, fail_rollback=True)
    r = run_store(store, [add_new("冲突")], msg_key="m1")
    assert r == {"status": "TX_FAILED", "rollback_failed": True}
    assert len(_rb_logs()) == 1 and wc.rollback_calls == 1
    con.close()


def test_revision_3b_assign_ids_fail_rollback_ok_keeps_validation_failed(db):
    put_state(db, emotions=json.dumps([em(id="evt_0005")], ensure_ascii=False),
              emotion_tombstones="[]", emotion_seq="5")
    store, con, wc = make_store(db, None)
    r = run_store(store, [add_new("冲突")], msg_key="m1")
    assert r == {"status": "VALIDATION_FAILED"}
    assert _rb_logs() == [] and wc.rollback_calls == 1
    con.close()


def test_revision_4_validate_final_state_fail_rollback_fail(db, monkeypatch):
    put_state(db, emotions="[]", emotion_tombstones="[]", emotion_seq="0")
    orig = E.validate_final_state
    monkeypatch.setattr(E, "validate_final_state", lambda *a, **k: False)
    store, con, wc = make_store(db, None, fail_rollback=True)
    r = run_store(store, [add_new("x")], msg_key="m1")
    assert r == {"status": "TX_FAILED", "rollback_failed": True}
    assert len(_rb_logs()) == 1 and wc.rollback_calls == 1
    monkeypatch.setattr(E, "validate_final_state", orig)
    con.close()


def test_revision_4b_validate_final_state_fail_rollback_ok_keeps_validation_failed(db, monkeypatch):
    put_state(db, emotions="[]", emotion_tombstones="[]", emotion_seq="0")
    orig = E.validate_final_state
    monkeypatch.setattr(E, "validate_final_state", lambda *a, **k: False)
    store, con, wc = make_store(db, None)
    r = run_store(store, [add_new("x")], msg_key="m1")
    assert r == {"status": "VALIDATION_FAILED"}
    assert _rb_logs() == [] and wc.rollback_calls == 1
    monkeypatch.setattr(E, "validate_final_state", orig)
    con.close()


def test_revision_5_unexpected_exception_rollback_fail(db, monkeypatch):
    put_state(db, emotions="[]", emotion_tombstones="[]", emotion_seq="0")
    def boom(*a, **k):
        raise RuntimeError("injected unexpected")
    monkeypatch.setattr(E, "merge_actions", boom)
    store, con, wc = make_store(db, None, fail_rollback=True)
    r = run_store(store, [add_new("x")], msg_key="m1")
    assert r == {"status": "TX_FAILED", "rollback_failed": True}
    assert len(_rb_logs()) == 1 and wc.rollback_calls == 1
    assert not any(l.get("event") == "unexpected_exception" and "status" in l for l in LOGS)
    assert any(l.get("event") == "unexpected_exception" for l in LOGS)
    con.close()


def test_revision_5b_unexpected_exception_rollback_ok_keeps_error(db, monkeypatch):
    put_state(db, emotions="[]", emotion_tombstones="[]", emotion_seq="0")
    def boom(*a, **k):
        raise RuntimeError("injected unexpected")
    monkeypatch.setattr(E, "merge_actions", boom)
    store, con, wc = make_store(db, None)
    r = run_store(store, [add_new("x")], msg_key="m1")
    assert r == {"status": "ERROR"}
    assert _rb_logs() == [] and wc.rollback_calls == 1
    con.close()


def test_revision_6_corrupt_branch_rollback_fail_not_corrupt(db):
    put_state(db, emotions=json.dumps([em()], ensure_ascii=False),
              emotion_tombstones="[]", emotion_seq="1")

    def hook(k, v, n):
        return "not-json" if (k == "emotions" and n == 2) else v

    store, con, wc = make_store(db, hook, fail_rollback=True)
    r = run_store(store, [], msg_key="m1")
    assert r == {"status": "TX_FAILED", "rollback_failed": True}
    assert len(_rb_logs()) == 1 and wc.rollback_calls == 1
    con.close()
