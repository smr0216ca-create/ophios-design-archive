# -*- coding: utf-8 -*-
"""T1–T156 验收测试（阶段 1：纯函数 + 可注入编排；不写线上库、不接入口）。"""
import ast
import builtins
import copy
import inspect
import json
import socket
import sys
import threading
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import emotion as E

NOW = 1_800_000_000
T0 = NOW - 1000
LOGS = []


@pytest.fixture(autouse=True)
def _logs():
    LOGS.clear()
    E.set_log_sink(LOGS.append)
    yield LOGS
    E.set_log_sink(None)


def em(**kw):
    e = {"id": "evt_0000", "rev": 1, "kind": "joy", "valence": 0.5, "intensity": 2,
         "confidence": 0.8, "cause": "因为被回应", "evidence": ["m0"],
         "recent_msgs": ["m0"], "status": "active", "raised": False, "raise_count": 0,
         "source": "model", "since_ts": T0, "last_ts": T0, "last_decay_ts": T0,
         "decay_source": "decay_v1"}
    e.update(kw)
    return e


def tomb(**kw):
    t = {"id": "evt_0009", "kind": "joy", "message_keys": ["a", "b"],
         "cause_sig": "c", "cleared_ts": T0}
    t.update(kw)
    return t


def st(emotions=None, tombs=None, seq=None):
    d = {}
    if emotions is not None:
        d["emotions"] = json.dumps(emotions, ensure_ascii=False)
    if tombs is not None:
        d["emotion_tombstones"] = json.dumps(tombs, ensure_ascii=False)
    if seq is not None:
        d["emotion_seq"] = str(seq)
    return d


class Store:
    def __init__(self, state=None, fail=False):
        self.state = dict(state or {})
        self.fail = fail
        self.commits = 0
        self.gets = 0

    def get(self, k):
        self.gets += 1
        return self.state.get(k)

    def persist(self, items, tombs, seq):
        if self.fail:
            self.fail = False
            raise RuntimeError("commit failed")
        tmp = dict(self.state)
        tmp["emotions"] = json.dumps(list(items.values()), ensure_ascii=False, sort_keys=True)
        tmp["emotion_tombstones"] = json.dumps(tombs, ensure_ascii=False, sort_keys=True)
        if seq is not None:
            tmp["emotion_seq"] = str(seq)
        self.state = tmp
        self.commits += 1


def load(store, key):
    raw = store.state.get(key)
    return None if raw is None else json.loads(raw)


def run(store, acts=None, *, msg_key="m1", now=NOW, mono=None, caller=None, lock=None):
    if caller is None:
        def caller(inputs, timeout=None):
            return copy.deepcopy(acts if acts is not None else [])
    if mono is None:
        mono = lambda: 0.0
    return E.update_emotions(msg_key, caller, store.get, store.persist,
                             lock=lock or threading.Lock(), now_fn=lambda: now,
                             monotonic_fn=mono)


def add_new(cause="开心", kind="joy", valence=0.5, confidence=0.8):
    return {"op": "add_new", "kind": kind, "valence": valence, "confidence": confidence, "cause": cause}


def act(op, tid="evt_0000"):
    return {"op": op, "target_id": tid}


def dropped_counts():
    return {(l["op"], l["target_id"], l["reason"], l["category"]): l["count"]
            for l in LOGS if set(l.keys()) == {"op", "target_id", "reason", "category", "count"}}


# ======================================================================
# T1–T8 三态 / 初始
# ======================================================================
def test_t001_missing_both():
    s = Store({})
    snap = E.read_snapshot(NOW, threading.Lock(), s.get)
    assert snap["ok"] and snap["view"] == {"items": [], "tombstones": []}
    assert snap["e_meta"] == {"key_source": "MISSING", "content_status": None}
    assert snap["t_meta"] == {"key_source": "MISSING", "content_status": None}
    assert any(l.get("event") == "missing" for l in LOGS)
    assert not any(l.get("event") == "corrupt" for l in LOGS)


def test_t002_only_emotions_missing():
    s = Store(st(tombs=[]))
    snap = E.read_snapshot(NOW, threading.Lock(), s.get)
    assert snap["ok"] and snap["e_meta"]["key_source"] == "MISSING"
    assert snap["t_meta"] == {"key_source": "PRESENT", "content_status": "VALID"}


def test_t003_only_tombstones_missing():
    s = Store(st(emotions=[]))
    snap = E.read_snapshot(NOW, threading.Lock(), s.get)
    assert snap["ok"] and snap["t_meta"]["key_source"] == "MISSING"
    assert snap["e_meta"] == {"key_source": "PRESENT", "content_status": "VALID"}


def test_t004_emotions_bad_json_corrupt_no_model():
    s = Store({"emotions": "{bad", "emotion_tombstones": "[]"})
    called = []
    r = run(s, caller=lambda i, timeout=None: called.append(1) or [])
    assert r["status"] == "CORRUPT" and not called and s.commits == 0
    p = E.parse_state_list("{bad", "emotions")
    assert not p["ok"] and p["content_status"] == "CORRUPT_JSON"


def test_t005_tombstone_bad_schema():
    s = Store(st(emotions=[], tombs=[{"id": "evt_1"}]))
    r = run(s, acts=[])
    assert r["status"] == "CORRUPT" and s.commits == 0
    assert E.parse_state_list(json.dumps([{"id": "evt_1"}]), "tombstones")["content_status"] == "CORRUPT_SCHEMA"


def test_t006_both_locks_missing_same_semantics():
    s = Store({})
    r = run(s, acts=[])
    assert r["status"] == "OK"
    assert s.commits == 1
    assert load(s, "emotions") == [] and load(s, "emotion_tombstones") == []
    assert "emotion_seq" not in s.state


def test_t007_missing_vs_explicit_empty_distinguishable():
    p_missing = E.parse_state_list(None, "emotions")
    p_empty = E.parse_state_list("[]", "emotions")
    assert p_missing["key_source"] == "MISSING" and p_missing["content_status"] is None
    assert p_empty["key_source"] == "PRESENT" and p_empty["content_status"] == "VALID"
    assert p_empty["items"] == []


def test_t008_seq_missing_rejects_new_allows_strengthen():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[]))
    r = run(s, acts=[add_new("新事"), act("strengthen")], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("add_new", "", "seq_unavailable", "REJECTED")] == 1
    ems = load(s, "emotions")
    assert len(ems) == 1 and ems[0]["intensity"] == 3 and "m1" in ems[0]["recent_msgs"]
    assert "emotion_seq" not in s.state


# ======================================================================
# T9–T23 时间戳 / 衰减
# ======================================================================
def test_t009_one_step_decay():
    o = em(intensity=2, last_decay_ts=T0, last_ts=T0, rev=1)
    d = E.apply_time_decay(o, T0 + 21600)
    assert d["intensity"] == 1 and d["last_decay_ts"] == T0 + 21600
    assert d["last_ts"] == T0 and d["rev"] == 1


def test_t010_two_steps_decay():
    d = E.apply_time_decay(em(intensity=3), T0 + 2 * 21600)
    assert d["intensity"] == 1 and d["status"] == "softening"


def test_t011_one_to_zero_tombstone():
    view, decayed, tombs, zero = E.build_view_full([em(intensity=1, recent_msgs=["m0"])], [], T0 + 21600)
    assert zero == {"evt_0000"} and view["items"] == []
    assert len(tombs) == 1 and tombs[0]["cleared_ts"] == T0 + 21600
    assert tombs[0]["message_keys"] == ["m0"]


def test_t012_no_double_decay_two_rounds():
    s = Store(st(emotions=[em(intensity=2, last_decay_ts=T0)], tombs=[]))
    assert run(s, acts=[], now=T0 + 21600, msg_key="a")["status"] == "OK"
    assert load(s, "emotions")[0]["intensity"] == 1
    assert run(s, acts=[], now=T0 + 21600, msg_key="b")["status"] == "OK"
    assert load(s, "emotions")[0]["intensity"] == 1


def test_t013_decay_last_decay_gt_last_ts_valid():
    e = em(intensity=2, last_ts=T0, last_decay_ts=T0 + 21600)
    assert E.validate_emotion(e) is True


def test_t014_decay_keeps_last_ts():
    d = E.apply_time_decay(em(intensity=2, last_ts=T0), T0 + 21600)
    assert d["last_ts"] == T0


def test_t015_strengthen_updates_fields_caps_3():
    d = E.deterministic_group_actions([act("strengthen")])[0]
    e = em(intensity=3, last_ts=T0, last_decay_ts=T0, rev=1)
    items, tomb_new, dropped, pending = E.merge_actions(NOW, "m1", [e], [], d, [], [], {"ok": True, "value": 1})
    x = items["evt_0000"]
    assert x["intensity"] == 3 and x["last_ts"] == NOW and x["last_decay_ts"] == NOW
    assert x["rev"] == 2 and x["raised"] is True and x["raise_count"] == 1


def test_t016_soften_updates_and_zero_goes_tomb():
    chosen, _, _, _ = E.deterministic_group_actions([act("soften")])
    items, tomb_new, _, _ = E.merge_actions(NOW, "m1", [em(intensity=2)], [], chosen, [], [], {"ok": True, "value": 1})
    assert items["evt_0000"]["intensity"] == 1 and items["evt_0000"]["status"] == "softening"
    assert items["evt_0000"]["last_ts"] == NOW and items["evt_0000"]["rev"] == 2
    chosen, _, _, _ = E.deterministic_group_actions([act("soften")])
    items, tomb_new, _, _ = E.merge_actions(NOW, "m2", [em(intensity=1, recent_msgs=["m0"])], [], chosen, [], [], {"ok": True, "value": 1})
    assert items == {} and tomb_new and tomb_new[0]["id"] == "evt_0000"


def test_t017_add_existing_rejected():
    ok, err = E.validate_model_action({"op": "add_existing", "target_id": "evt_0000"})
    assert not ok and err == "unknown_op"


def test_t018_clear_tombstone():
    chosen, _, _, _ = E.deterministic_group_actions([act("clear")])
    items, tomb_new, _, _ = E.merge_actions(NOW, "m1", [em(recent_msgs=["m0"])], [], chosen, [], [], {"ok": True, "value": 1})
    assert items == {} and len(tomb_new) == 1
    t = tomb_new[0]
    assert t["cleared_ts"] == NOW and "m1" in t["message_keys"]


def test_t019_tx_failure_rolls_back():
    before = st(emotions=[em()], tombs=[], seq=1)
    s = Store(before, fail=True)
    r = run(s, acts=[act("strengthen")], msg_key="m1")
    assert r["status"] == "TX_FAILED" and s.state == before and s.commits == 0


def test_t020_clock_rollback_no_decay():
    o = em(intensity=1, last_decay_ts=T0)
    d = E.apply_time_decay(o, T0 - 5)
    assert d == o and d is not o


def test_t021_concurrent_future_within_skew_and_stale():
    e2 = em(intensity=3, last_ts=NOW + 250, last_decay_ts=NOW + 250)
    assert E.validate_timestamp_window([e2], [], NOW) is None
    sv = {"items": [em(intensity=2)], "tombstones": []}
    lv = {"items": [e2], "tombstones": []}
    assert E.snapshot_is_stale(sv, lv, {"ok": True, "value": 1}, {"ok": True, "value": 1}) is True


def test_t022_future_over_skew_corrupt():
    e2 = em(last_ts=NOW + 301)
    assert E.validate_timestamp_window([e2], [], NOW) == "CORRUPT_SCHEMA"


def test_t023_decay_pure_idempotent():
    o = em(intensity=3)
    snap = copy.deepcopy(o)
    r1 = E.apply_time_decay(o, T0 + 21600)
    r2 = E.apply_time_decay(o, T0 + 21600)
    assert r1 == r2 and o == snap


# ======================================================================
# T24–T35 msg_key / 重试
# ======================================================================
def test_t024_first_strengthen():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1))
    assert run(s, acts=[act("strengthen")], msg_key="m1")["status"] == "OK"
    e = load(s, "emotions")[0]
    assert e["intensity"] == 3 and "m1" in e["recent_msgs"]


def test_t025_second_strengthen_duplicate():
    s = Store(st(emotions=[em(recent_msgs=["m1"])], tombs=[], seq=1))
    assert run(s, acts=[act("strengthen")], msg_key="m1")["status"] == "OK"
    assert dropped_counts()[("strengthen", "evt_0000", "duplicate_msg", "REJECTED")] == 1
    assert load(s, "emotions")[0]["intensity"] == 2


def test_t026_add_existing_never_accepted():
    valid, rejected = E.sanitize_actions([{"op": "add_existing", "target_id": "evt_0000"}])
    assert valid == [] and rejected[0]["reason"] == "invalid_action:unknown_op"


def test_t027_duplicate_in_full_window_blocked():
    s = Store(st(emotions=[em(recent_msgs=["m1", "m2", "m3"])], tombs=[], seq=1))
    run(s, acts=[act("strengthen")], msg_key="m1")
    assert dropped_counts()[("strengthen", "evt_0000", "duplicate_msg", "REJECTED")] == 1


def test_t028_first_soften():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1))
    assert run(s, acts=[act("soften")], msg_key="m1")["status"] == "OK"
    e = load(s, "emotions")[0]
    assert e["intensity"] == 1 and "m1" in e["recent_msgs"]


def test_t029_second_soften_duplicate():
    s = Store(st(emotions=[em(recent_msgs=["m1"])], tombs=[], seq=1))
    run(s, acts=[act("soften")], msg_key="m1")
    assert dropped_counts()[("soften", "evt_0000", "duplicate_msg", "REJECTED")] == 1
    assert load(s, "emotions")[0]["intensity"] == 2


def test_t030_after_clear_ref_hit_skip_add_new_allowed():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1))
    run(s, acts=[act("clear")], msg_key="m1")
    t = load(s, "emotion_tombstones")[0]
    tid = t["id"]
    assert "m1" in t["message_keys"]
    r = run(s, acts=[act("ref_tombstone", tid)], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("ref_tombstone", tid, "tombstone_duplicate", "SKIPPED_DUPLICATE")] == 1
    r = run(s, acts=[add_new("重新开心")], msg_key="m1")
    assert r["status"] == "OK" and len(load(s, "emotions")) == 1
    assert load(s, "emotions")[0]["id"] == "evt_0001"


def test_t031_different_msgs_strengthen_keep_last3():
    e = em(intensity=1, recent_msgs=["a", "b", "c"])
    s = Store(st(emotions=[e], tombs=[], seq=1))
    run(s, acts=[act("strengthen")], msg_key="d", now=NOW)
    e = load(s, "emotions")[0]
    assert e["recent_msgs"] == ["b", "c", "d"] and e["intensity"] == 2


def test_t032_same_msg_two_targets():
    s = Store(st(emotions=[em(id="evt_0000"), em(id="evt_0001", recent_msgs=[])], tombs=[], seq=2))
    r = run(s, acts=[act("strengthen", "evt_0000"), act("strengthen", "evt_0001")], msg_key="m1")
    assert r["status"] == "OK"
    ems = {e["id"]: e for e in load(s, "emotions")}
    assert "m1" in ems["evt_0000"]["recent_msgs"] and "m1" in ems["evt_0001"]["recent_msgs"]


def test_t033_tx_fail_then_retry_succeeds():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1), fail=True)
    assert run(s, acts=[act("strengthen")], msg_key="m1")["status"] == "TX_FAILED"
    assert run(s, acts=[act("strengthen")], msg_key="m1")["status"] == "OK"
    assert "m1" in load(s, "emotions")[0]["recent_msgs"]


def test_t034_stale_then_retry_succeeds():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1))
    cnt = {"e": 0}
    orig_get = s.get

    def get2(k):
        v = orig_get(k)
        if k == "emotions":
            cnt["e"] += 1
            if cnt["e"] == 2:
                # 模型调用后第二把锁读到并发改动：改可见字段 intensity
                raw = json.loads(v)
                raw[0]["intensity"] = 1
                return json.dumps(raw)
        return v
    r = E.update_emotions("m1", lambda i, timeout=None: [act("strengthen")], get2, s.persist,
                          lock=threading.Lock(), now_fn=lambda: NOW, monotonic_fn=lambda: 0)
    assert r["status"] == "STALE"
    assert s.commits == 1 and load(s, "emotions")[0]["intensity"] == 1
    assert run(s, acts=[act("strengthen")], msg_key="m1")["status"] == "OK"
    assert "m1" in load(s, "emotions")[0]["recent_msgs"]


def test_t035_model_fail_retry_succeeds():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1))
    def bad(inputs, timeout=None):
        raise ValueError("boom")
    r = E.update_emotions("m1", bad, s.get, s.persist, lock=threading.Lock(),
                          now_fn=lambda: NOW, monotonic_fn=lambda: 0)
    assert r["status"] == "MODEL_FAILED"
    assert run(s, acts=[act("strengthen")], msg_key="m1")["status"] == "OK"


# ======================================================================
# T36–T44 动作组合 / 排列
# ======================================================================
@pytest.mark.parametrize("acts,winner,losers", [
    ([act("strengthen"), act("clear")], "clear", ["strengthen"]),
    ([act("clear"), act("strengthen")], "clear", ["strengthen"]),
])
def test_t036_strengthen_clear_clear_wins(acts, winner, losers):
    chosen, _, _, dropped = E.deterministic_group_actions(acts)
    assert len(chosen) == 1 and chosen[0]["op"] == winner
    assert {d["op"] for d in dropped} == set(losers)
    assert all(d["category"] == "DROPPED_BY_PRIORITY" for d in dropped)


def test_t037_clear_soften_clear_wins():
    chosen, _, _, dropped = E.deterministic_group_actions([act("soften"), act("clear")])
    assert chosen[0]["op"] == "clear" and dropped[0]["op"] == "soften"


def test_t038_soften_strengthen_soften_wins():
    chosen, _, _, dropped = E.deterministic_group_actions([act("strengthen"), act("soften")])
    assert chosen[0]["op"] == "soften" and dropped[0]["op"] == "strengthen"


def test_t039_duplicate_same_op():
    chosen, _, _, dropped = E.deterministic_group_actions([act("strengthen"), act("strengthen")])
    assert len(chosen) == 1 and len(dropped) == 1
    assert dropped[0]["reason"] == "duplicate_action"
    assert E.aggregate_diag(dropped)[0]["count"] == 1


def test_t040_multi_target_permutations_same():
    A = [act("clear", "evt_0001"), act("soften", "evt_0000"), add_new("a"), add_new("b")]
    B = [add_new("b"), act("soften", "evt_0000"), add_new("a"), act("clear", "evt_0001")]
    def norm(acts):
        c, r, n, d = E.deterministic_group_actions(acts)
        return c, E.aggregate_diag(d), n
    assert norm(A) == norm(B)


def test_t041_two_new_sorted_ids():
    s = Store(st(emotions=[], tombs=[], seq=0))
    r = run(s, acts=[add_new("b", kind="sad"), add_new("a", kind="joy")])
    assert r["status"] == "OK"
    ems = load(s, "emotions")
    assert [e["id"] for e in ems] == ["evt_0000", "evt_0001"]
    assert ems[0]["kind"] == "joy" and ems[1]["kind"] == "sad"
    assert load(s, "emotion_seq") == 2


def test_t042_duplicate_new():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("同"), add_new("同")])
    assert dropped_counts()[("add_new", "", "duplicate_new", "REJECTED")] == 1
    assert len(load(s, "emotions")) == 1


def test_t043_same_kind_diff_cause():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("因A"), add_new("因B")])
    assert len(load(s, "emotions")) == 2


def test_t044_invalid_plus_valid():
    s = Store(st(emotions=[], tombs=[], seq=0))
    r = run(s, acts=[{"op": "bad"}, add_new("好的")])
    assert r["status"] == "OK" and len(load(s, "emotions")) == 1
    assert any(l.get("reason") == "invalid_action:unknown_op" for l in LOGS)


# ======================================================================
# T45–T53 墓碑引用
# ======================================================================
def test_t045_ref_hit_skip():
    s = Store(st(emotions=[], tombs=[tomb(id="evt_0001", message_keys=["m1"])], seq=2))
    r = run(s, acts=[act("ref_tombstone", "evt_0001")], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("ref_tombstone", "evt_0001", "tombstone_duplicate", "SKIPPED_DUPLICATE")] == 1


def test_t046_ref_exists_not_hit():
    s = Store(st(emotions=[], tombs=[tomb(id="evt_0001", message_keys=["x"])], seq=2))
    run(s, acts=[act("ref_tombstone", "evt_0001")], msg_key="m1")
    assert dropped_counts()[("ref_tombstone", "evt_0001", "tomb_ref_not_hit", "REJECTED")] == 1


def test_t047_ref_expired():
    s = Store(st(emotions=[], tombs=[tomb(id="evt_0001", cleared_ts=NOW - E.TOMBSTONE_WIN - 1)], seq=2))
    run(s, acts=[act("ref_tombstone", "evt_0001")], msg_key="m1")
    assert dropped_counts()[("ref_tombstone", "evt_0001", "tomb_not_found_or_expired", "REJECTED")] == 1


def test_t048_ref_not_found():
    s = Store(st(emotions=[], tombs=[], seq=1))
    run(s, acts=[act("ref_tombstone", "evt_0007")], msg_key="m1")
    assert dropped_counts()[("ref_tombstone", "evt_0007", "tomb_not_found_or_expired", "REJECTED")] == 1


def test_t049_ref_hit_log_has_no_msg_key_or_text():
    s = Store(st(emotions=[], tombs=[tomb(id="evt_0001", message_keys=["secret-msg"])], seq=2))
    run(s, acts=[act("ref_tombstone", "evt_0001")], msg_key="secret-msg")
    for l in LOGS:
        assert "secret-msg" not in json.dumps(l, ensure_ascii=False)


def test_t050_seq_missing_mixed():
    s = Store(st(emotions=[em()], tombs=[]))
    r = run(s, acts=[add_new("新"), act("strengthen")], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("add_new", "", "seq_unavailable", "REJECTED")] == 1
    assert load(s, "emotions")[0]["intensity"] == 3


def test_t051_seq_corrupt_mixed():
    s = Store(dict(st(emotions=[em()], tombs=[]), emotion_seq="abc"))
    r = run(s, acts=[add_new("新"), act("strengthen")], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("add_new", "", "seq_unavailable", "REJECTED")] == 1
    assert load(s, "emotions")[0]["intensity"] == 3


def test_t052_duplicate_ref():
    s = Store(st(emotions=[], tombs=[tomb(id="evt_0001", message_keys=["x"])], seq=2))
    run(s, acts=[act("ref_tombstone", "evt_0001"), act("ref_tombstone", "evt_0001")], msg_key="m1")
    assert dropped_counts()[("ref_tombstone", "evt_0001", "duplicate_action", "REJECTED")] == 1


def test_t053_ref_and_new_independent():
    s = Store(st(emotions=[], tombs=[tomb(id="evt_0001", message_keys=["x"])], seq=2))
    r = run(s, acts=[act("ref_tombstone", "evt_0001"), add_new("新")], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("ref_tombstone", "evt_0001", "tomb_ref_not_hit", "REJECTED")] == 1
    ems = load(s, "emotions")
    assert len(ems) == 1 and ems[0]["id"] == "evt_0002"


# ======================================================================
# T54–T58 排序 / 日志隐私
# ======================================================================
def test_t054_reorder_same_final_state():
    acts1 = [act("strengthen"), add_new("a"), act("clear", "evt_0001")]
    acts2 = list(reversed(acts1))
    outs = []
    for a in (acts1, acts2):
        s = Store(st(emotions=[em(id="evt_0000"), em(id="evt_0001")], tombs=[], seq=2))
        run(s, acts=a, msg_key="m1")
        outs.append((load(s, "emotions"), load(s, "emotion_tombstones"), load(s, "emotion_seq")))
    assert outs[0] == outs[1]


def test_t055_reorder_same_dropped():
    a1 = [act("strengthen", "evt_0000"), act("strengthen", "evt_0000"), act("clear", "evt_0099")]
    res = []
    for a in (a1, list(reversed(a1))):
        LOGS.clear()
        s = Store(st(emotions=[em()], tombs=[], seq=1))
        run(s, acts=a, msg_key="m1")
        res.append(dropped_counts())
    assert res[0] == res[1]


def test_t056_logs_no_user_text():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("这句是用户原话秘密")])
    blob = json.dumps(LOGS, ensure_ascii=False)
    assert "用户原话秘密" not in blob
    for l in LOGS:
        assert "cause" not in l and "evidence" not in l


def test_t057_logs_no_cause_evidence():
    s = Store(st(emotions=[em(cause="私密原因", evidence=["m0"])], tombs=[], seq=1))
    run(s, acts=[act("strengthen")], msg_key="m1")
    blob = json.dumps(LOGS, ensure_ascii=False)
    assert "私密原因" not in blob and "evidence" not in blob


def test_t058_sorting_does_not_affect_execution():
    acts = [act("strengthen", "evt_0000"), act("soften", "evt_0001")]
    outs = []
    for a in (acts, [acts[1], acts[0]]):
        s = Store(st(emotions=[em(id="evt_0000"), em(id="evt_0001")], tombs=[], seq=2))
        run(s, acts=a, msg_key="m1")
        outs.append((load(s, "emotions"), load(s, "emotion_tombstones")))
    assert outs[0] == outs[1]


# ======================================================================
# T59–T65 旧 evidence / 迁移流程
# ======================================================================
def test_t059_old_evidence_object_corrupt():
    e = em(evidence={"her": "x", "snippet": "y"})
    p = E.parse_state_list(json.dumps([e], ensure_ascii=False), "emotions")
    assert not p["ok"] and p["content_status"] == "CORRUPT_SCHEMA"


def test_t060_evidence_validation():
    assert E.validate_emotion(em(evidence=["m1"])) is True
    assert E.validate_emotion(em(evidence={"a": 1})) is False
    assert E.validate_emotion(em(evidence=["a", "b", "c", "d"])) is False
    assert E.validate_emotion(em(evidence=[""])) is False
    assert E.validate_emotion(em(evidence=[1])) is False


def test_t061_no_key_readonly_strict_ok():
    p = E.parse_state_list(None, "emotions")
    assert p["ok"] and p["key_source"] == "MISSING" and p["items"] == []


@pytest.mark.skip(reason="T62 属部署前运维只读检查/暂停流程，阶段 1 无线上数据库访问权限，未执行")
def test_t062_old_format_pauses_deploy():
    pass


@pytest.mark.skip(reason="T63 属管理员备份文件逐字节留档，阶段 1 不接触线上数据，未执行")
def test_t063_backup_bytes_equal():
    pass


@pytest.mark.skip(reason="T64 属迁移中途失败的人工流程，阶段 1 未获迁移授权，未执行")
def test_t064_migration_fail_keeps_original():
    pass


@pytest.mark.skip(reason="T65 属未授权不迁移的流程检查，阶段 1 不执行任何迁移，未执行")
def test_t065_no_migration_without_auth():
    pass


# ======================================================================
# T66–T80 超时 / 预算 / 失败
# ======================================================================
def test_t066_call_1s_ok():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    vals = iter([0.0, 1.0])
    assert run(s, acts=[act("strengthen")], mono=lambda: next(vals))["status"] == "OK"


def test_t067_call_59s_ok():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    vals = iter([0.0, 59.0])
    assert run(s, acts=[act("strengthen")], mono=lambda: next(vals))["status"] == "OK"


def test_t068_call_61s_budget_exceeded_actions_dropped_decay_still_commits():
    e = em(intensity=2, since_ts=T0 - 21600, last_ts=T0 - 21600, last_decay_ts=T0 - 21600)
    s = Store(st(emotions=[e], tombs=[], seq=1))
    now = T0
    vals = iter([0.0, 61.0])
    r = run(s, acts=[act("strengthen")], now=now, mono=lambda: next(vals))
    assert r["status"] == "CALL_BUDGET_EXCEEDED"
    x = load(s, "emotions")[0]
    assert x["intensity"] == 1 and "m1" not in x["recent_msgs"]
    assert s.commits == 1


def test_t069_concurrent_future_visible_stale_invisible_not_stale():
    sv = {"items": [E.dto_of(em(intensity=2))], "tombstones": []}
    e_vis = em(intensity=3, last_ts=NOW + 5, last_decay_ts=NOW + 5)
    lv_vis = {"items": [E.dto_of(e_vis)], "tombstones": []}
    assert E.snapshot_is_stale(sv, lv_vis, {"ok": True, "value": 1}, {"ok": True, "value": 1}) is True
    e_invis = em(intensity=2, last_ts=NOW + 5, last_decay_ts=NOW + 5)
    lv_invis = {"items": [E.dto_of(e_invis)], "tombstones": []}
    assert E.snapshot_is_stale(sv, lv_invis, {"ok": True, "value": 1}, {"ok": True, "value": 1}) is False


def test_t070_concurrent_future_301_corrupt():
    e2 = em(last_ts=NOW + 301)
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    orig = s.get
    calls = {"e": 0}
    def get2(k):
        if k == "emotions":
            calls["e"] += 1
            if calls["e"] == 2:
                return json.dumps([e2], ensure_ascii=False)
        return orig(k)
    r = E.update_emotions("m1", lambda i, timeout=None: [act("strengthen")], get2, s.persist,
                          lock=threading.Lock(), now_fn=lambda: NOW, monotonic_fn=lambda: 0)
    assert r["status"] == "CORRUPT" and s.commits == 0


def test_t071_timeout_with_legal_future_not_corrupt():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    orig = s.get
    calls = {"e": 0}
    def get2(k):
        if k == "emotions":
            calls["e"] += 1
            if calls["e"] == 2:
                return json.dumps([em(last_ts=NOW + 5, last_decay_ts=NOW + 5)], ensure_ascii=False)
        return orig(k)
    def to(inputs, timeout=None):
        raise TimeoutError("late")
    r = E.update_emotions("m1", to, get2, s.persist, lock=threading.Lock(),
                          now_fn=lambda: NOW, monotonic_fn=lambda: 0)
    assert r["status"] == "CALL_TIMEOUT"


def test_t072_timeout_still_decays_and_cleans():
    e = em(intensity=1, last_decay_ts=T0)
    expired = tomb(id="evt_0001", cleared_ts=T0 - E.TOMBSTONE_WIN - 1)
    s = Store(st(emotions=[e], tombs=[expired], seq=2))
    now = T0 + 21600
    def to(inputs, timeout=None):
        raise TimeoutError("x")
    r = E.update_emotions("m1", to, s.get, s.persist, lock=threading.Lock(),
                          now_fn=lambda: now, monotonic_fn=lambda: 0)
    assert r["status"] == "CALL_TIMEOUT"
    assert load(s, "emotions") == []
    tombs = load(s, "emotion_tombstones")
    assert [t["id"] for t in tombs] == ["evt_0000"] and tombs[0]["cleared_ts"] == now


def test_t073_adapter_timeout_error():
    def c(inputs, timeout=None):
        raise TimeoutError("t")
    with pytest.raises(E.HardTimeoutError):
        E.model_call_adapter(c, {}, 60)


@pytest.mark.skip(reason="T74 永久阻塞需真实底层 HTTP 客户端与 60 秒实测，阶段 1 未启用模型调用、不跑真实网络等待")
def test_t074_real_blocking_times_out():
    pass


def test_t075_requests_timeout_adapter():
    def c(inputs, timeout=None):
        raise requests.exceptions.Timeout("t")
    with pytest.raises(E.HardTimeoutError):
        E.model_call_adapter(c, {}, 60)


def test_t076_timeout_late_result_not_merged():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    def c(inputs, timeout=None):
        raise TimeoutError("late")
    r = run(s, caller=c, msg_key="m1")
    assert r["status"] == "CALL_TIMEOUT" and s.commits == 1
    assert load(s, "emotions")[0]["intensity"] == 2


def test_t077_timeout_single_commit():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    def c(inputs, timeout=None):
        raise TimeoutError("x")
    run(s, caller=c)
    assert s.commits == 1


def test_t078_budget_excludes_first_snapshot_read():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    orig = s.get
    def slow_get(k):
        import time
        time.sleep(0.05)
        return orig(k)
    vals = iter([10.0, 69.5])  # 差 59.5s：调用前读快照的 50ms 不计入
    r = E.update_emotions("m1", lambda i, timeout=None: [act("strengthen")], slow_get, s.persist,
                          lock=threading.Lock(), now_fn=lambda: NOW, monotonic_fn=lambda: next(vals))
    assert r["status"] == "OK"


def test_t079_budget_61s():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    vals = iter([0.0, 61.0])
    assert run(s, acts=[act("strengthen")], mono=lambda: next(vals))["status"] == "CALL_BUDGET_EXCEEDED"


def test_t080_generic_exception_model_failed():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    def c(inputs, timeout=None):
        raise ValueError("boom")
    assert run(s, caller=c)["status"] == "MODEL_FAILED"


# ======================================================================
# T81–T85 参数 / 结构
# ======================================================================
def test_t081_msg_key_flow_consistent():
    s = Store(st(emotions=[em(recent_msgs=["m0"], evidence=["m0"])], tombs=[], seq=1))
    run(s, acts=[act("clear")], msg_key="m1")
    t = load(s, "emotion_tombstones")[0]
    assert "m1" in t["message_keys"]
    s2 = Store(st(emotions=[], tombs=[], seq=0))
    run(s2, acts=[add_new("x")], msg_key="m2")
    e = load(s2, "emotions")[0]
    assert e["evidence"] == ["m2"] and e["recent_msgs"] == ["m2"]


def test_t082_now_flow_consistent():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("x")], now=NOW, msg_key="m1")
    e = load(s, "emotions")[0]
    assert e["since_ts"] == e["last_ts"] == e["last_decay_ts"] == NOW
    s = Store(st(emotions=[em(since_ts=T0)], tombs=[], seq=1))
    run(s, acts=[act("clear")], now=NOW, msg_key="m1")
    assert load(s, "emotion_tombstones")[0]["cleared_ts"] == NOW


def test_t083_no_implicit_now_msg_key():
    src = inspect.getsource(E)
    assert "MSG_KEY_SYS" not in src and "NOW =" not in src
    assert "now" in inspect.signature(E.new_candidate_dedup).parameters
    assert "msg_key" in inspect.signature(E.new_candidate_dedup).parameters
    assert "now" in inspect.signature(E.merge_actions).parameters
    assert "msg_key" in inspect.signature(E.merge_actions).parameters


def test_t084_pending_new_no_id_or_msg_key_exact():
    pend, _ = E.new_candidate_dedup([add_new("x")], NOW, "m1")
    assert set(pend[0].keys()) == E.PENDING_NEW_KEYS
    assert "id" not in pend[0] and "msg_key" not in pend[0]
    out, seq, ids = E.assign_ids({}, pend, [], set(), {"ok": True, "value": 0})
    assert set(out["evt_0000"].keys()) == E.EMOTION_KEYS


def test_t085_final_state_exact_keys():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("x")])
    e = load(s, "emotions")[0]
    assert set(e.keys()) == E.EMOTION_KEYS and E.validate_emotion(e)


# ======================================================================
# T86–T95 优先级 / 重试 / 目标
# ======================================================================
def test_t086_c_s():
    chosen, _, _, dropped = E.deterministic_group_actions([act("clear"), act("soften")])
    assert chosen[0]["op"] == "clear"
    assert dropped == [E.diag("soften", "evt_0000", "same_target_priority", "DROPPED_BY_PRIORITY")]


def test_t087_c_r_s_r():
    c, _, _, d = E.deterministic_group_actions([act("clear"), act("strengthen")])
    assert c[0]["op"] == "clear" and d[0]["op"] == "strengthen"
    c, _, _, d = E.deterministic_group_actions([act("soften"), act("strengthen")])
    assert c[0]["op"] == "soften" and d[0]["op"] == "strengthen"


def test_t088_c_s_r():
    chosen, _, _, dropped = E.deterministic_group_actions([act("strengthen"), act("soften"), act("clear")])
    assert chosen[0]["op"] == "clear"
    assert {d["op"] for d in dropped} == {"soften", "strengthen"}
    assert all(d["category"] == "DROPPED_BY_PRIORITY" for d in dropped)


def test_t089_clear_rejected_no_fallback_soften():
    e = em(recent_msgs=["m1"])
    items, tomb_new, dropped, _ = E.merge_actions(
        NOW, "m1", [e], [], [act("clear")], [], [], {"ok": True, "value": 1})
    assert items["evt_0000"]["intensity"] == 2  # 没有回退执行 soften
    assert dropped[0]["reason"] == "duplicate_msg" and tomb_new == []


def test_t090_clear_target_missing_no_fallback():
    chosen, _, _, d = E.deterministic_group_actions([act("clear", "evt_0009"), act("soften", "evt_0009")])
    items, tomb_new, dropped, _ = E.merge_actions(NOW, "m1", [em()], [], chosen, [], [], {"ok": True, "value": 1})
    reasons = {(x["op"], x["reason"]) for x in dropped + d}
    assert ("clear", "target_not_found") in reasons
    assert ("soften", "same_target_priority") in reasons


def test_t091_duplicate_action_once():
    chosen, _, _, dropped = E.deterministic_group_actions([act("soften"), act("soften")])
    assert len(chosen) == 1 and len(dropped) == 1


def test_t092_multi_target_random_permutations():
    acts = [act("strengthen", "evt_0001"), act("soften", "evt_0000"), act("clear", "evt_0002")]
    outs = []
    for a in (acts, [acts[2], acts[0], acts[1]], list(reversed(acts))):
        s = Store(st(emotions=[em(id="evt_0000"), em(id="evt_0001"), em(id="evt_0002")], tombs=[], seq=3))
        run(s, acts=a, msg_key="m1")
        outs.append((load(s, "emotions"), load(s, "emotion_tombstones")))
    assert outs[0] == outs[1] == outs[2]


def test_t093_same_msg_two_targets_t093():
    s = Store(st(emotions=[em(id="evt_0000", recent_msgs=[]), em(id="evt_0001", recent_msgs=[])], tombs=[], seq=2))
    # 两个目标用同一 msg，各自成功
    r = run(s, acts=[act("strengthen", "evt_0000"), act("strengthen", "evt_0001")], msg_key="m1")
    assert r["status"] == "OK"
    ems = load(s, "emotions")
    assert all("m1" in e["recent_msgs"] for e in ems)


def test_t094_same_msg_same_target_second_duplicate():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[], seq=1))
    run(s, acts=[act("strengthen")], msg_key="m1")
    run(s, acts=[act("strengthen")], msg_key="m1")
    assert dropped_counts()[("strengthen", "evt_0000", "duplicate_msg", "REJECTED")] == 1
    assert load(s, "emotions")[0]["intensity"] == 3  # 只加了一次


def test_t095_rejected_does_not_consume_msg_key():
    s = Store(st(emotions=[em(id="evt_0000"), em(id="evt_0001", recent_msgs=[])], tombs=[], seq=2))
    r = run(s, acts=[act("clear", "evt_0099"), act("strengthen", "evt_0001")], msg_key="m1")
    assert r["status"] == "OK"
    ems = {e["id"]: e for e in load(s, "emotions")}
    assert "m1" in ems["evt_0001"]["recent_msgs"]
    assert any(l.get("reason") == "target_not_found" for l in LOGS)


# ======================================================================
# T96–T100 诊断
# ======================================================================
def test_t096_diag_exact_keys():
    d = E.diag("clear", "evt_0000", "duplicate_msg", "REJECTED")
    assert set(d.keys()) == {"op", "target_id", "reason", "category"}
    a = E.aggregate_diag([d])[0]
    assert set(a.keys()) == {"op", "target_id", "reason", "category", "count"}


def test_t097_duplicate_dropped_aggregate():
    d = E.diag("add_new", "", "duplicate_new", "REJECTED")
    out = E.aggregate_diag([d, copy.deepcopy(d)])
    assert len(out) == 1 and out[0]["count"] == 2


def test_t098_same_event_reason_diff_op_separate():
    a = E.diag("strengthen", "evt_0000", "target_not_found", "REJECTED")
    b = E.diag("soften", "evt_0000", "target_not_found", "REJECTED")
    assert len(E.aggregate_diag([a, b])) == 2


def test_t099_permutation_dropped_identical():
    acts = [act("strengthen", "evt_0000"), act("soften", "evt_0000"), act("clear", "evt_0000")]
    outs = []
    for a in (acts, list(reversed(acts))):
        _, _, _, d = E.deterministic_group_actions(a)
        outs.append(E.aggregate_diag(d))
    assert outs[0] == outs[1]


def test_t100_log_projection_exact_keys():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    run(s, acts=[act("clear", "evt_0099")], msg_key="m1")
    proj = [l for l in LOGS if set(l.keys()) == {"op", "target_id", "reason", "category", "count"}]
    assert proj and set(proj[0].keys()) == {"op", "target_id", "reason", "category", "count"}


# ======================================================================
# T101–T109 evidence
# ======================================================================
def test_t101_evidence_empty_valid():
    assert E.validate_emotion(em(evidence=[])) is True


def test_t102_evidence_missing_invalid():
    e = em()
    e.pop("evidence")
    assert E.validate_emotion(e) is False


def test_t103_evidence_empty_string_invalid():
    assert E.validate_emotion(em(evidence=[""])) is False


def test_t104_evidence_duplicate_invalid():
    assert E.validate_emotion(em(evidence=["m1", "m1"])) is False


def test_t105_evidence_over3_invalid():
    assert E.validate_emotion(em(evidence=["a", "b", "c", "d"])) is False


def test_t106_evidence_non_str_invalid():
    assert E.validate_emotion(em(evidence=["a", 3])) is False


def test_t107_old_format_no_auto_convert():
    p = E.parse_state_list(json.dumps([em(evidence=[{"snippet": "x"}])]), "emotions")
    assert p["ok"] is False and p["content_status"] == "CORRUPT_SCHEMA" and p["items"] == []


def test_t108_no_msg_key_empty_lists():
    pend, _ = E.new_candidate_dedup([add_new("x")], NOW, None)
    assert pend[0]["evidence"] == [] and pend[0]["recent_msgs"] == []


def test_t109_evidence_recent_independent():
    assert E.validate_emotion(em(evidence=["a"], recent_msgs=[""])) is False
    assert E.validate_emotion(em(evidence=[""], recent_msgs=["a"])) is False
    assert E.validate_emotion(em(evidence=["a"], recent_msgs=["b"])) is True


# ======================================================================
# T110–T121 时间戳边界
# ======================================================================
def test_t110_since_le_last_decay():
    assert E.validate_emotion(em(since_ts=T0 + 10, last_decay_ts=T0)) is False


def test_t111_last_decay_gt_last_ts_valid():
    assert E.validate_emotion(em(since_ts=T0, last_ts=T0, last_decay_ts=T0 + 50)) is True


def test_t112_future_last_decay_within_skew_valid_no_decay():
    e = em(intensity=1, since_ts=T0, last_ts=T0, last_decay_ts=NOW + 100)
    assert E.validate_timestamp_window([e], [], NOW) is None
    assert E.apply_time_decay(e, NOW) == e


def test_t113_elapsed_zero():
    o = em(intensity=1)
    assert E.apply_time_decay(o, T0) == o


def test_t114_elapsed_negative_no_max():
    o = em(intensity=1, last_decay_ts=T0 + 500)
    d = E.apply_time_decay(o, T0 + 100)
    assert d == o and d["last_decay_ts"] == T0 + 500


def test_t115_5h59m_unchanged():
    o = em(intensity=1, last_decay_ts=T0)
    d = E.apply_time_decay(o, T0 + 21540)
    assert d == o


def test_t116_6h_zero_one_tomb():
    view, dec, td, zero = E.build_view_full([em(intensity=1, last_decay_ts=T0)], [], T0 + 21600)
    assert zero == {"evt_0000"} and len(td) == 1 and view["items"] == []


def test_t117_12h_intensity2_one_tomb():
    view, dec, td, zero = E.build_view_full([em(intensity=2, last_decay_ts=T0)], [], T0 + 43200)
    assert zero == {"evt_0000"} and len(td) == 1


def test_t118_strengthen_resets_decay_clock():
    e = em(intensity=1, last_decay_ts=T0, last_ts=T0)
    chosen, _, _, _ = E.deterministic_group_actions([act("strengthen")])
    now = T0 + 21540
    items, *_ = E.merge_actions(now, "m1", [e], [], chosen, [], [], {"ok": True, "value": 1})
    x = items["evt_0000"]
    assert x["intensity"] == 2 and x["last_decay_ts"] == now and x["last_ts"] == now


def test_t119_resume_after_future_timestamp():
    e = em(intensity=2, last_decay_ts=NOW + 300)
    assert E.apply_time_decay(e, NOW + 300) == e
    assert E.apply_time_decay(e, NOW + 300 + 21600)["intensity"] == 1


def test_t120_over_skew_corrupt_both_locks():
    s = Store(st(emotions=[em(last_ts=NOW + 301)], tombs=[], seq=1))
    called = []
    r = run(s, acts=[], caller=lambda i, timeout=None: called.append(1) or [])
    assert r["status"] == "CORRUPT" and not called and s.commits == 0


def test_t121_future_cleared_ts_not_expired_early():
    t = tomb(cleared_ts=NOW + 250)
    assert len(E.clean_tombs_sorted([t], NOW)) == 1
    assert len(E.clean_tombs_sorted([t], NOW + 250 + E.TOMBSTONE_WIN)) == 0


# ======================================================================
# T122–T129 最终状态 / 事务
# ======================================================================
def test_t122_active_tomb_disjoint():
    items = {"evt_0000": em()}
    tombs = [tomb(id="evt_0000")]
    assert E.validate_final_state(items, tombs, 1, {"ok": True, "value": 1}, 0, [], {"evt_0000"}) is False


def test_t123_clear_and_decay_zero_single_tomb():
    e = em(intensity=1, last_decay_ts=T0)
    s = Store(st(emotions=[e], tombs=[], seq=1))
    now = T0 + 21600
    r = run(s, acts=[act("clear")], msg_key="m1", now=now)
    assert r["status"] == "OK"
    assert load(s, "emotions") == []
    tombs = load(s, "emotion_tombstones")
    assert len(tombs) == 1 and tombs[0]["id"] == "evt_0000"


def test_t124_same_id_tomb_conflict_not_merged():
    a = tomb(id="evt_0000", cleared_ts=T0)
    b = tomb(id="evt_0000", cleared_ts=T0 + 10)
    out, conflict = E.merge_tombstones([a], [], [b], NOW)
    assert conflict is True and len(out) == 1 and out[0]["cleared_ts"] == T0


def test_t125_id_not_reused_after_tomb_expiry():
    expired = tomb(id="evt_0000", cleared_ts=NOW - E.TOMBSTONE_WIN - 1)
    s = Store(st(emotions=[], tombs=[expired], seq=1))
    r = run(s, acts=[add_new("新")], msg_key="m1")
    assert r["status"] == "OK"
    assert [e["id"] for e in load(s, "emotions")] == ["evt_0001"]
    assert load(s, "emotion_seq") == 2 and load(s, "emotion_tombstones") == []


def test_t126_seq_monotonic():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("a")], msg_key="m1")
    run(s, acts=[add_new("b")], msg_key="m2")
    assert load(s, "emotion_seq") == 2


def test_t127_commit_failure_rolls_back_all():
    before = st(emotions=[em()], tombs=[], seq=1)
    s = Store(before, fail=True)
    r = run(s, acts=[act("strengthen"), add_new("x")], msg_key="m1")
    assert r["status"] == "TX_FAILED" and s.state == before


def test_t129_final_exact_keys():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("x")])
    for e in load(s, "emotions"):
        assert set(e.keys()) == E.EMOTION_KEYS


# ======================================================================
# T130–T147 新增
# ======================================================================
def test_t130_adapter_whitelist():
    for exc in (TimeoutError("x"), socket.timeout("x"), requests.exceptions.Timeout("x")):
        def c(i, timeout=None, e=exc):
            raise e
        with pytest.raises(E.HardTimeoutError):
            E.model_call_adapter(c, {}, 60)
    def c2(i, timeout=None):
        raise ValueError("v")
    with pytest.raises(ValueError):
        E.model_call_adapter(c2, {}, 60)


def test_t131_fake_timeout_name_not_matched():
    class TimeoutError(Exception):
        pass
    def c(i, timeout=None):
        raise TimeoutError("fake")
    with pytest.raises(TimeoutError):  # 原样上抛，不变成 HardTimeoutError
        E.model_call_adapter(c, {}, 60)


def test_t132_static_undefined_locals():
    tree = ast.parse(Path(E.__file__).read_text(encoding="utf-8"))
    builtin = set(dir(builtins))
    globals_ = set(E.__dict__.keys())
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        defined = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
        if fn.args.vararg:
            defined.add(fn.args.vararg.arg)
        if fn.args.kwarg:
            defined.add(fn.args.kwarg.arg)
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    for x in ast.walk(t):
                        if isinstance(x, ast.Name):
                            defined.add(x.id)
            elif isinstance(n, (ast.For, ast.comprehension)):
                tgt = n.target
                for x in ast.walk(tgt):
                    if isinstance(x, ast.Name):
                        defined.add(x.id)
            elif isinstance(n, ast.withitem) and n.optional_vars is not None:
                for x in ast.walk(n.optional_vars):
                    if isinstance(x, ast.Name):
                        defined.add(x.id)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    defined.add((a.asname or a.name).split(".")[0])
            elif isinstance(n, ast.ImportFrom):
                for a in n.names:
                    defined.add(a.asname or a.name)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                defined.add(n.name)
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                assert n.id in defined or n.id in builtin or n.id in globals_, (fn.name, n.id)


def test_t133_first_lock_window_corrupt_no_model():
    s = Store(st(emotions=[em(last_ts=NOW + 400)], tombs=[], seq=1))
    called = []
    r = run(s, caller=lambda i, timeout=None: called.append(1) or [])
    assert r["status"] == "CORRUPT" and not called and s.commits == 0


def test_t134_second_lock_window_corrupt_no_write():
    s = Store(st(emotions=[em()], tombs=[], seq=1))
    orig = s.get
    cnt = {"n": 0}
    def get2(k):
        if k == "emotions":
            cnt["n"] += 1
            if cnt["n"] == 2:
                return json.dumps([em(last_ts=NOW + 400)], ensure_ascii=False)
        return orig(k)
    r = E.update_emotions("m1", lambda i, timeout=None: [act("strengthen")], get2, s.persist,
                          lock=threading.Lock(), now_fn=lambda: NOW, monotonic_fn=lambda: 0)
    assert r["status"] == "CORRUPT" and s.commits == 0


def test_t135_each_time_field_window():
    assert E.validate_timestamp_window([em(since_ts=NOW + 400)], [], NOW) == "CORRUPT_SCHEMA"
    assert E.validate_timestamp_window([em(last_ts=NOW + 400)], [], NOW) == "CORRUPT_SCHEMA"
    assert E.validate_timestamp_window([em(last_decay_ts=NOW + 400)], [], NOW) == "CORRUPT_SCHEMA"
    assert E.validate_timestamp_window([], [tomb(cleared_ts=NOW + 400)], NOW) == "CORRUPT_SCHEMA"


def test_t136_last_decay_gt_last_ts_not_window_error():
    e = em(since_ts=T0, last_ts=T0, last_decay_ts=NOW)
    assert E.validate_timestamp_window([e], [], NOW) is None


def test_t137_dict_key_id_mismatch():
    items = {"evt_0001": em(id="evt_0000")}
    assert E.validate_final_state(items, [], 1, {"ok": True, "value": 1}, 0, [], {"evt_0000"}) is False


def test_t138_final_seq_mismatch():
    items = {"evt_0000": em()}
    assert E.validate_final_state(items, [], 2, {"ok": True, "value": 1}, 0, [], {"evt_0000"}) is False


def test_t139_seq_missing_no_backfill():
    s = Store(st(emotions=[em(recent_msgs=["m0"])], tombs=[]))
    r = run(s, acts=[act("strengthen")], msg_key="m1")
    assert r["status"] == "OK" and "emotion_seq" not in s.state


def test_t140_new_id_conflicts_tomb():
    items = {}
    pend, _ = E.new_candidate_dedup([add_new("x")], NOW, "m1")
    tombs = [tomb(id="evt_0000")]
    res = E.assign_ids(items, pend, tombs, {"evt_0000"}, {"ok": True, "value": 0})
    assert res is None
    assert E.validate_final_state({}, tombs, 1, {"ok": True, "value": 0}, 0, [], {"evt_0000"}) is False


def test_t141_uuid_style_keep_order_last3():
    e = em(recent_msgs=["zzz-last-lex", "aaa-first-lex", "mmm-mid"])
    t = E.mk_tomb(e, "000-newest", NOW)
    # 保序末尾 3 个 = aaa-first-lex, mmm-mid, 000-newest → 排序
    assert t["message_keys"] == sorted(["aaa-first-lex", "mmm-mid", "000-newest"])


def test_t142_permutation_recent_msgs_same():
    acts = [act("strengthen"), act("soften")]
    recent = []
    for a in (acts, list(reversed(acts))):
        chosen, _, _, _ = E.deterministic_group_actions(a)
        items, *_ = E.merge_actions(NOW, "m1", [em(recent_msgs=["m0"], intensity=2)], [], chosen, [], [], {"ok": True, "value": 1})
        recent.append(items["evt_0000"]["recent_msgs"])
    assert recent[0] == recent[1]


def test_t143_duplicate_tomb_conflict_diag_validation_failed():
    old = tomb(id="evt_0005", cleared_ts=T0, message_keys=["a", "b"])
    s = Store(st(emotions=[], tombs=[old], seq=5))
    orig_get = s.get
    cnt = {"n": 0}
    # 第二把锁读到重复同 ID 墓碑（数据冲突）
    def get2(k):
        if k == "emotion_tombstones":
            cnt["n"] += 1
            if cnt["n"] == 2:
                return json.dumps([old, dict(old, message_keys=["c"])], ensure_ascii=False)
        return orig_get(k)
    r = E.update_emotions("m1", lambda i, timeout=None: [add_new("x")], get2, s.persist,
                          lock=threading.Lock(), now_fn=lambda: NOW, monotonic_fn=lambda: 0)
    assert r["status"] == "VALIDATION_FAILED"
    assert any(l.get("reason") == "tomb_duplicate_id_conflict" for l in LOGS)
    assert s.state["emotion_tombstones"] == json.dumps([old], ensure_ascii=False)


def test_t144_new_then_strengthen_evidence_stays():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("x")], msg_key="m1")
    run(s, acts=[act("strengthen")], msg_key="m2")
    e = load(s, "emotions")[0]
    assert e["evidence"] == ["m1"] and e["recent_msgs"] == ["m1", "m2"]


def test_t145_new_then_soften_evidence_stays():
    s = Store(st(emotions=[], tombs=[], seq=0))
    run(s, acts=[add_new("x")], msg_key="m1")
    run(s, acts=[act("strengthen")], msg_key="m2")
    run(s, acts=[act("soften")], msg_key="m3")
    e = load(s, "emotions")[0]
    assert e["evidence"] == ["m1"] and e["recent_msgs"] == ["m1", "m2", "m3"] and e["intensity"] == 1


def test_t146_clear_tomb_keys_from_recent_not_evidence():
    e = em(evidence=["origin"], recent_msgs=["r1", "r2"])
    chosen, _, _, _ = E.deterministic_group_actions([act("clear")])
    _, tomb_new, _, _ = E.merge_actions(NOW, "r3", [e], [], chosen, [], [], {"ok": True, "value": 1})
    assert tomb_new[0]["message_keys"] == sorted(["r1", "r2", "r3"])
    assert "origin" not in tomb_new[0]["message_keys"]


def test_t147_tx_rollback_evidence_unchanged():
    before = st(emotions=[em(evidence=["m0"])], tombs=[], seq=1)
    s = Store(before, fail=True)
    run(s, acts=[act("strengthen")], msg_key="m1")
    assert load(s, "emotions")[0]["evidence"] == ["m0"]
    assert s.state == before


# ======================================================================
# T148–T156 第十九轮
# ======================================================================
def test_t148_empty_seq0_one_new():
    s = Store(st(emotions=[], tombs=[], seq=0))
    r = run(s, acts=[add_new("x")], msg_key="m1")
    assert r["status"] == "OK"
    assert [e["id"] for e in load(s, "emotions")] == ["evt_0000"]
    assert load(s, "emotion_seq") == 1


def test_t149_existing_seq1_one_new():
    s = Store(st(emotions=[em(id="evt_0000")], tombs=[], seq=1))
    r = run(s, acts=[add_new("x")], msg_key="m2")
    assert r["status"] == "OK"
    assert sorted(e["id"] for e in load(s, "emotions")) == ["evt_0000", "evt_0001"]
    assert load(s, "emotion_seq") == 2


def test_t150_seq3_two_new_contiguous():
    s = Store(st(emotions=[], tombs=[], seq=3))
    r = run(s, acts=[add_new("b"), add_new("a", kind="sad")], msg_key="m1")
    assert r["status"] == "OK"
    ems = load(s, "emotions")
    assert [e["id"] for e in ems] == ["evt_0003", "evt_0004"]
    assert load(s, "emotion_seq") == 5


def test_t151_conflict_with_existing_item_evt0005():
    before = st(emotions=[em(id="evt_0005")], tombs=[], seq=5)
    s = Store(before)
    r = run(s, acts=[add_new("x")], msg_key="m1")
    assert r["status"] == "VALIDATION_FAILED" and s.state == before and s.commits == 0


def test_t152_conflict_with_tombstone_evt0005():
    before = st(emotions=[], tombs=[tomb(id="evt_0005")], seq=5)
    s = Store(before)
    r = run(s, acts=[add_new("x")], msg_key="m1")
    assert r["status"] == "VALIDATION_FAILED" and s.state == before
    assert [t["id"] for t in load(s, "emotion_tombstones")] == ["evt_0005"]


def test_t153_seq_missing_new_rejected_no_backfill():
    before = st(emotions=[], tombs=[])
    s = Store(before)
    r = run(s, acts=[add_new("x")], msg_key="m1")
    assert r["status"] == "OK"
    assert dropped_counts()[("add_new", "", "seq_unavailable", "REJECTED")] == 1
    assert "emotion_seq" not in s.state and load(s, "emotions") == []


def test_t154_tampered_n_new_rejected():
    pend, _ = E.new_candidate_dedup([add_new("x")], NOW, "m1")
    out, seq, ids = E.assign_ids({}, pend, [], set(), {"ok": True, "value": 0})
    assert len(ids) == 1
    assert E.validate_final_state(out, [], seq, {"ok": True, "value": 0}, 2, ids, set()) is False
    assert E.validate_final_state(out, [], seq, {"ok": True, "value": 0}, 1, ids + ids, set()) is False


def test_t155_no_new_strengthen_seq_unchanged():
    s = Store(st(emotions=[em(id="evt_0000", intensity=2, recent_msgs=[]) ], tombs=[], seq=1))
    r = run(s, acts=[act("strengthen")], msg_key="m1")
    assert r["status"] == "OK" and load(s, "emotion_seq") == 1
    assert load(s, "emotions")[0]["intensity"] == 3


@pytest.mark.parametrize("bad_status", [["active"], {"a": 1}, 3, None, True])
def test_t156_status_type_corrupt_no_write(bad_status):
    e = em()
    e["status"] = bad_status
    assert E.validate_emotion(e) is False
    before = {"emotions": json.dumps([e], ensure_ascii=False), "emotion_tombstones": "[]", "emotion_seq": "1"}
    s = Store(before)
    r = run(s, acts=[act("strengthen")], msg_key="m1")
    assert r["status"] == "CORRUPT" and s.state == before and s.commits == 0
