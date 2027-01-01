# -*- coding: utf-8 -*-
"""Ophios 情绪系统 Phase 2 · 阶段 1：纯函数与可注入编排。

严格依据第十七/十八/十九轮冻结设计实现。本文件不导入 server.py、不连接数据库、
不注册任何聊天入口。update_emotions 的读写通过注入的 store / persist 完成，
真实 SQLite 事务绑定留待阶段 2。
"""
import copy
import json
import math
import re
import socket
import threading
import time

# ---------------------------------------------------------------- 常量
DECAY_PERIOD_SEC = 21600
DECAY_STEP = 1
DECAY_RULE_ID = "decay_v1"
CLOCK_SKEW = 300
HARD_TIMEOUT_SEC = 60
BUDGET_SEC = 60
ACTIVE_MAX = 32
TOMBSTONE_WIN = 2592000
RECENT_CAP = 3
EV_CAP = 3

EMOTION_KEYS = {"id", "rev", "kind", "valence", "intensity", "confidence", "cause",
                "evidence", "recent_msgs", "status", "raised", "raise_count", "source",
                "since_ts", "last_ts", "last_decay_ts", "decay_source"}
TOMB_KEYS = {"id", "kind", "message_keys", "cause_sig", "cleared_ts"}
PENDING_NEW_KEYS = {"kind", "valence", "confidence", "cause", "evidence", "recent_msgs",
                    "since_ts", "last_ts", "last_decay_ts", "decay_source", "status",
                    "raised", "raise_count", "rev", "intensity", "source"}
DTO_KEYS = {"id", "rev", "kind", "valence", "intensity", "confidence", "cause",
            "evidence", "recent_msgs", "status", "raised", "raise_count"}
STATUS = {"active", "softening"}
ACTION_KEYS = {
    "clear": {"op", "target_id"},
    "soften": {"op", "target_id"},
    "strengthen": {"op", "target_id"},
    "ref_tombstone": {"op", "target_id"},
    "add_new": {"op", "kind", "valence", "confidence", "cause"},
}
ID_RE = re.compile(r"^evt_(0[0-9]{3}|[1-9][0-9]{3,})$")
PRIORITY = {"clear": 0, "soften": 1, "strengthen": 2}

RESULT_APPLIED = "APPLIED"
RESULT_SKIPPED = "SKIPPED_DUPLICATE"
RESULT_REJECTED = "REJECTED"
RESULT_DROPPED_PRIORITY = "DROPPED_BY_PRIORITY"

EMOTION_LOCK = threading.Lock()


class HardTimeoutError(Exception):
    pass


# 日志只有枚举/ID/计数，不允许出现用户原文、cause/evidence/snippet
_LOG_SINK = None
LOG_FIELDS = {"kind", "event", "op", "target_id", "reason", "category", "count",
              "status", "stage", "emotion", "tombstone"}


def set_log_sink(fn):
    """测试注入日志接收器；生产由阶段 2/3 绑定。默认丢弃（no-op）。"""
    global _LOG_SINK
    _LOG_SINK = fn


def _emit(rec):
    if _LOG_SINK is not None:
        _LOG_SINK(dict(rec))


def log_event(event, **kw):
    rec = {"kind": "event", "event": event}
    rec.update(kw)
    _emit(rec)


def log_diag(d):
    _emit({"kind": "diag", "op": d["op"], "target_id": d["target_id"],
           "reason": d["reason"], "category": d["category"]})


def log_actions(status, aggregated):
    # 日志投影 exact keys：{op,target_id,reason,category,count}
    for d in aggregated:
        rec = {"op": d["op"], "target_id": d["target_id"], "reason": d["reason"],
               "category": d["category"], "count": d["count"]}
        _emit(rec)


# ---------------------------------------------------------------- 基础判定
def _reject_const(x):
    raise ValueError("non-finite")


def strict_loads(s):
    if not isinstance(s, str):
        raise TypeError("not str")
    return json.loads(s, parse_constant=_reject_const)


def is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def is_str(x, lo=0, hi=64):
    return isinstance(x, str) and lo <= len(x) <= hi and x.strip() == x


def is_valid_id(x):
    return isinstance(x, str) and ID_RE.match(x) is not None


is_id_str = is_valid_id
is_kind = lambda x: is_str(x, 1, 32)
is_valence = lambda x: is_num(x) and -1.0 <= x <= 1.0
is_confidence = lambda x: is_num(x) and 0.0 <= x <= 1.0
is_cause = lambda x: is_str(x, 0, 200)


def is_key_list(x, cap):
    if not isinstance(x, list) or len(x) > cap:
        return False
    for s in x:
        if not isinstance(s, str):
            return False
        if not (1 <= len(s) <= 64) or s.strip() != s:
            return False
    return len(x) == len(set(x))


def dedupe_keep_order(seq):
    seen = set()
    out = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ---------------------------------------------------------------- 结构校验
def validate_emotion(e):
    if not isinstance(e, dict):
        return False
    if set(e.keys()) != EMOTION_KEYS:
        return False
    if not is_valid_id(e["id"]):
        return False
    if not (is_int(e["rev"]) and e["rev"] >= 1):
        return False
    if not is_str(e["kind"], 1, 32):
        return False
    if not (is_num(e["valence"]) and -1.0 <= e["valence"] <= 1.0):
        return False
    if not (is_int(e["intensity"]) and e["intensity"] in (1, 2, 3)):
        return False
    if not (is_num(e["confidence"]) and 0.0 <= e["confidence"] <= 1.0):
        return False
    if not is_str(e["cause"], 0, 200):
        return False
    if not is_key_list(e["evidence"], EV_CAP):
        return False
    if not is_key_list(e["recent_msgs"], RECENT_CAP):
        return False
    # 先判 str，防 list/dict 不可哈希引发 TypeError
    if not isinstance(e["status"], str):
        return False
    if e["status"] not in STATUS:
        return False
    if not isinstance(e["raised"], bool):
        return False
    if not (is_int(e["raise_count"]) and e["raise_count"] >= 0):
        return False
    if not is_str(e["source"], 0, 64):
        return False
    for k in ("since_ts", "last_ts", "last_decay_ts"):
        if not (is_int(e[k]) and e[k] >= 0):
            return False
    if e["since_ts"] > e["last_ts"]:
        return False
    if e["since_ts"] > e["last_decay_ts"]:
        return False
    if not is_str(e["decay_source"], 0, 64):
        return False
    return True


def validate_tombstone(t):
    if not isinstance(t, dict):
        return False
    if set(t.keys()) != TOMB_KEYS:
        return False
    if not is_valid_id(t["id"]):
        return False
    if not is_str(t["kind"], 1, 32):
        return False
    if not is_key_list(t["message_keys"], RECENT_CAP):
        return False
    if t["message_keys"] != sorted(t["message_keys"]):
        return False
    if not is_str(t["cause_sig"], 0, 64):
        return False
    if not (is_int(t["cleared_ts"]) and t["cleared_ts"] >= 0):
        return False
    return True


def validate_timestamp_window(items, tombs, now):
    lim = now + CLOCK_SKEW
    for e in items:
        if not isinstance(e, dict):
            return "CORRUPT_SCHEMA"
        for k in ("since_ts", "last_ts", "last_decay_ts"):
            v = e.get(k)
            if not is_int(v) or v < 0 or v > lim:
                return "CORRUPT_SCHEMA"
    for t in tombs:
        if not isinstance(t, dict):
            return "CORRUPT_SCHEMA"
        v = t.get("cleared_ts")
        if not is_int(v) or v < 0 or v > lim:
            return "CORRUPT_SCHEMA"
    return None


# ---------------------------------------------------------------- 三态解析
def parse_state_list(raw_text, kind):
    if raw_text is None:
        return {"ok": True, "key_source": "MISSING", "content_status": None,
                "items": [], "raw_present": False}
    if not isinstance(raw_text, str):
        return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_JSON",
                "items": [], "raw_present": True}
    try:
        parsed = strict_loads(raw_text)
    except Exception:
        return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_JSON",
                "items": [], "raw_present": True}
    if not isinstance(parsed, list):
        return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_SCHEMA",
                "items": [], "raw_present": True}
    for it in parsed:
        ok = validate_emotion(it) if kind == "emotions" else validate_tombstone(it)
        if not ok:
            return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_SCHEMA",
                    "items": [], "raw_present": True}
    return {"ok": True, "key_source": "PRESENT", "content_status": "VALID",
            "items": parsed, "raw_present": True}


def normalize_state_list(parsed):
    if not parsed["ok"]:
        return {"ok": False, "key_source": parsed["key_source"],
                "content_status": parsed["content_status"], "items": [], "was_missing": False}
    return {"ok": True, "key_source": parsed["key_source"],
            "content_status": parsed["content_status"],
            "items": [copy.deepcopy(x) for x in parsed["items"]],
            "was_missing": parsed["key_source"] == "MISSING"}


def parse_seq_state(raw):
    if raw is None:
        return {"ok": True, "key_source": "MISSING", "content_status": None, "value": None}
    if isinstance(raw, bool):
        return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_SCHEMA", "value": None}
    try:
        s = str(raw).strip()
        v = int(s)
    except Exception:
        return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_SCHEMA", "value": None}
    if v < 0 or str(v) != s:
        return {"ok": False, "key_source": "PRESENT", "content_status": "CORRUPT_SCHEMA", "value": None}
    return {"ok": True, "key_source": "PRESENT", "content_status": "VALID", "value": v}


# ---------------------------------------------------------------- 时间戳 / 衰减
def apply_time_decay(obj, now):
    elapsed = now - obj["last_decay_ts"]
    if elapsed <= 0:
        return dict(obj)
    steps = elapsed // DECAY_PERIOD_SEC
    if steps == 0:
        return dict(obj)
    out = dict(obj)
    new_i = obj["intensity"] - steps * DECAY_STEP
    out["last_decay_ts"] = obj["last_decay_ts"] + steps * DECAY_PERIOD_SEC
    if new_i <= 0:
        out["intensity"] = 0
    else:
        out["intensity"] = new_i
        if new_i <= 1:
            out["status"] = "softening"
    return out


def derive_cause_sig(cause):
    return re.sub(r"\s+", " ", cause).strip()[:64]


def mk_tomb(e, msg_key, now):
    ordered = dedupe_keep_order(e["recent_msgs"] + ([msg_key] if msg_key else []))
    latest3 = ordered[-RECENT_CAP:]
    return {"id": e["id"], "kind": e["kind"], "message_keys": sorted(latest3),
            "cause_sig": derive_cause_sig(e["cause"]), "cleared_ts": now}


def clean_tombs_sorted(tombs, now):
    live = [t for t in tombs
            if not ((now - t["cleared_ts"]) >= TOMBSTONE_WIN and t["cleared_ts"] <= now)]
    live = sorted(live, key=lambda t: t["id"])
    return [{"id": t["id"], "kind": t["kind"], "message_keys": sorted(t["message_keys"]),
             "cause_sig": t["cause_sig"], "cleared_ts": t["cleared_ts"]} for t in live]


def build_view_full(items, tombs, now):
    decayed_to_zero = set()
    decayed = []
    decay_tombs = []
    for e in items:
        d = apply_time_decay(e, now)
        if d["intensity"] <= 0:
            # 只有确实推进过衰减档（steps>=1）才归零为墓碑
            if e["last_decay_ts"] + ((now - e["last_decay_ts"]) // DECAY_PERIOD_SEC) * DECAY_PERIOD_SEC > e["last_decay_ts"]:
                decayed_to_zero.add(d["id"])
                decay_tombs.append({"id": d["id"], "kind": d["kind"],
                                    "message_keys": sorted(d["recent_msgs"][-RECENT_CAP:]),
                                    "cause_sig": derive_cause_sig(d["cause"]),
                                    "cleared_ts": now})
            continue
        decayed.append(d)
    live_tombs = [t for t in tombs
                  if not ((now - t["cleared_ts"]) >= TOMBSTONE_WIN and t["cleared_ts"] <= now)]
    tomb_view = [{"id": t["id"], "kind": t["kind"], "message_keys": sorted(t["message_keys"]),
                  "cause_sig": t["cause_sig"], "cleared_ts": t["cleared_ts"]} for t in live_tombs]
    return {"items": decayed, "tombstones": tomb_view}, decayed, decay_tombs, decayed_to_zero


def dto_of(e):
    return {"id": e["id"], "rev": e["rev"], "kind": e["kind"], "valence": e["valence"],
            "intensity": e["intensity"], "confidence": e["confidence"], "cause": e["cause"],
            "evidence": sorted(e["evidence"]), "recent_msgs": list(e["recent_msgs"]),
            "status": e["status"], "raised": e["raised"], "raise_count": e["raise_count"]}


def build_model_inputs(snapshot):
    return {"emotions": [dto_of(e) for e in snapshot["view"]["items"]],
            "tombstones": [dict(t) for t in snapshot["view"]["tombstones"]]}


def _proj_emotion(e):
    d = dto_of(e)
    return (d["id"], d["rev"], d["kind"], d["valence"], d["intensity"], d["confidence"],
            d["cause"], tuple(d["evidence"]), tuple(d["recent_msgs"]), d["status"],
            d["raised"], d["raise_count"])


def proj(view):
    acts = tuple(sorted(_proj_emotion(e) for e in view["items"]))
    tombs = tuple(sorted((t["id"], t["kind"], tuple(sorted(t["message_keys"])),
                          t["cause_sig"], t["cleared_ts"]) for t in view["tombstones"]))
    return acts, tombs


def snapshot_is_stale(sv, lv, sseq, lseq):
    if sseq["ok"] and lseq["ok"] and sseq["value"] != lseq["value"]:
        return True
    if (not sseq["ok"]) != (not lseq["ok"]):
        return True
    return proj(sv) != proj(lv)


# ---------------------------------------------------------------- 动作校验与归并
def validate_model_action(a):
    if not isinstance(a, dict):
        return False, "not_object"
    op = a.get("op")
    if not isinstance(op, str) or op not in ACTION_KEYS:
        return False, "unknown_op"
    if set(a.keys()) != ACTION_KEYS[op]:
        return False, "schema_keys"
    if op in ("clear", "soften", "strengthen", "ref_tombstone"):
        if not is_valid_id(a["target_id"]):
            return False, "bad_target_id"
        return True, None
    if not is_kind(a["kind"]):
        return False, "bad_kind"
    if not is_valence(a["valence"]):
        return False, "bad_valence"
    if not is_confidence(a["confidence"]):
        return False, "bad_confidence"
    if not is_cause(a["cause"]):
        return False, "bad_cause"
    return True, None


def diag(op, target_id, reason, category):
    return {"op": op, "target_id": target_id, "reason": reason, "category": category}


def sanitize_actions(raw):
    if not isinstance(raw, list):
        return [], [diag("?", "", "acts_not_list", RESULT_REJECTED)]
    valid = []
    rejected = []
    for a in raw:
        ok, err = validate_model_action(a)
        if ok:
            valid.append(a)
        else:
            if isinstance(a, dict):
                op = a.get("op", "?")
                if not isinstance(op, str):
                    op = str(op)[:32]
            else:
                op = "?"
            rejected.append(diag(op, "", "invalid_action:" + err, RESULT_REJECTED))
    return valid, rejected


def deterministic_group_actions(valid):
    chosen, refs, news, dropped = [], [], [], []
    amap = {}
    for a in valid:
        if a["op"] in PRIORITY:
            k = (a["target_id"], a["op"])
            if k in amap:
                dropped.append(diag(a["op"], a["target_id"], "duplicate_action", RESULT_REJECTED))
            else:
                amap[k] = a
        elif a["op"] == "ref_tombstone":
            refs.append(a)
        else:
            news.append(a)
    groups = {}
    for (tid, op), a in amap.items():
        groups.setdefault(tid, []).append(a)
    for tid in sorted(groups):
        arr = sorted(groups[tid], key=lambda x: PRIORITY[x["op"]])
        chosen.append(arr[0])
        for x in arr[1:]:
            dropped.append(diag(x["op"], tid, "same_target_priority", RESULT_DROPPED_PRIORITY))
    refs_dedup = {}
    ref_out = []
    for a in sorted(refs, key=lambda x: x["target_id"]):
        if a["target_id"] in refs_dedup:
            dropped.append(diag("ref_tombstone", a["target_id"], "duplicate_action", RESULT_REJECTED))
        else:
            refs_dedup[a["target_id"]] = a
            ref_out.append(a)
    news_sorted = sorted(news, key=lambda a: (a["kind"], a["valence"], a["confidence"], a["cause"]))
    return chosen, ref_out, news_sorted, dropped


def new_candidate_dedup(news_sorted, now, msg_key):
    out = []
    dropped = []
    seen = set()
    for a in news_sorted:
        k = (a["kind"], a["valence"], a["confidence"], a["cause"])
        if k in seen:
            dropped.append(diag("add_new", "", "duplicate_new", RESULT_REJECTED))
            continue
        seen.add(k)
        out.append({"kind": a["kind"], "valence": a["valence"], "confidence": a["confidence"],
                    "cause": a["cause"],
                    "evidence": [msg_key] if msg_key else [],
                    "recent_msgs": [msg_key] if msg_key else [],
                    "since_ts": now, "last_ts": now, "last_decay_ts": now,
                    "decay_source": DECAY_RULE_ID, "status": "active", "raised": False,
                    "raise_count": 0, "rev": 1, "intensity": 1, "source": "model"})
    return out, dropped


def merge_actions(now, msg_key, decayed_items, tomb_view, chosen, refs, news_sorted, seq_state):
    items = {e["id"]: copy.deepcopy(e) for e in decayed_items}
    dropped = []
    tomb_new = []
    removed = set()
    tmap = {t["id"]: t for t in tomb_view}
    for a in refs:
        t = tmap.get(a["target_id"])
        if t is None:
            dropped.append(diag("ref_tombstone", a["target_id"], "tomb_not_found_or_expired", RESULT_REJECTED))
        elif msg_key and msg_key in t["message_keys"]:
            dropped.append(diag("ref_tombstone", a["target_id"], "tombstone_duplicate", RESULT_SKIPPED))
        else:
            dropped.append(diag("ref_tombstone", a["target_id"], "tomb_ref_not_hit", RESULT_REJECTED))
    for a in chosen:
        tid = a["target_id"]
        e = items.get(tid)
        op = a["op"]
        if e is None:
            dropped.append(diag(op, tid, "target_not_found", RESULT_REJECTED))
            continue
        if msg_key and msg_key in e["recent_msgs"]:
            dropped.append(diag(op, tid, "duplicate_msg", RESULT_REJECTED))
            continue
        if op == "strengthen":
            e["intensity"] = min(3, e["intensity"] + 1)
            e["raised"] = True
            e["raise_count"] += 1
            e["status"] = "active"
            e["rev"] += 1
            e["last_ts"] = now
            e["last_decay_ts"] = now
            if msg_key:
                e["recent_msgs"] = (e["recent_msgs"] + [msg_key])[-RECENT_CAP:]
            items[tid] = e
        elif op == "soften":
            ni = e["intensity"] - 1
            if ni <= 0:
                removed.add(tid)
                tomb_new.append(mk_tomb(e, msg_key, now))
                continue
            e["intensity"] = ni
            if ni <= 1:
                e["status"] = "softening"
            e["rev"] += 1
            e["last_ts"] = now
            e["last_decay_ts"] = now
            if msg_key:
                e["recent_msgs"] = (e["recent_msgs"] + [msg_key])[-RECENT_CAP:]
            items[tid] = e
        elif op == "clear":
            removed.add(tid)
            tomb_new.append(mk_tomb(e, msg_key, now))
    for tid in removed:
        items.pop(tid, None)
    pending = []
    if news_sorted:
        if not seq_state["ok"] or seq_state["value"] is None:
            for a in news_sorted:
                dropped.append(diag("add_new", "", "seq_unavailable", RESULT_REJECTED))
        else:
            ded, dd = new_candidate_dedup(news_sorted, now, msg_key)
            dropped += dd
            room = max(0, ACTIVE_MAX - len(items))
            if len(ded) > room:
                for a in ded[room:]:
                    dropped.append(diag("add_new", "", "active_max_dropped", RESULT_REJECTED))
                ded = ded[:room]
            pending = ded
    return items, tomb_new, dropped, pending


def merge_tombstones(existing_clean, decay_tombs, act_tombs, now):
    out = []
    seen = set()
    conflict = False
    for t in existing_clean + decay_tombs + act_tombs:
        if t["id"] in seen:
            conflict = True
            log_diag(diag("merge_tombstones", t["id"], "tomb_duplicate_id_conflict", RESULT_REJECTED))
            continue
        seen.add(t["id"])
        out.append(dict(t))
    return out, conflict


# ---------------------------------------------------------------- ID / seq / 最终校验
def assign_ids(items, pending, final_tombs, prev_ids, seq_state):
    out = copy.deepcopy(items)
    used = set(out) | set(prev_ids) | {t["id"] for t in final_tombs}
    new_ids = []
    old_val = seq_state["value"] if (seq_state["ok"] and seq_state["value"] is not None) else None
    if pending:
        if old_val is None:
            return None
        nxt = old_val
        for p in pending:
            if not is_int(nxt) or nxt < 0:
                return None
            cid = "evt_%04d" % nxt
            if cid in used:
                return None
            if not is_valid_id(cid):
                return None
            out[cid] = {**p, "id": cid}
            used.add(cid)
            new_ids.append(cid)
            nxt += 1
        final_seq = nxt
    else:
        final_seq = old_val
    return out, final_seq, new_ids


def calculate_final_seq(seq_state, n_new):
    if not seq_state["ok"] or seq_state["value"] is None:
        return None
    return seq_state["value"] + n_new


def validate_final_state(items, tombs, seq, old_seq_state, n_new, new_ids, prev_ids):
    if not is_int(n_new) or n_new < 0:
        return False
    if not isinstance(new_ids, list) or not all(isinstance(x, str) for x in new_ids):
        return False
    if len(new_ids) != len(set(new_ids)):
        return False
    if len(new_ids) != n_new:
        return False
    if not isinstance(items, dict) or not isinstance(tombs, list):
        return False
    for k, e in items.items():
        if not isinstance(e, dict):
            return False
        if k != e.get("id"):
            return False
        if not validate_emotion(e):
            return False
    eids = [e["id"] for e in items.values()]
    if len(eids) != len(set(eids)):
        return False
    tids = []
    for t in tombs:
        if not isinstance(t, dict) or "id" not in t:
            return False
        tids.append(t["id"])
    if len(tids) != len(set(tids)):
        return False
    for t in tombs:
        if not validate_tombstone(t):
            return False
    if set(items) & set(tids):
        return False
    for nid in new_ids:
        if nid in prev_ids:
            return False
        if nid in tids:
            return False
        if nid not in items:
            return False
        if not is_valid_id(nid):
            return False
    for k in items:
        if k not in new_ids and k not in prev_ids:
            return False
    old_ok = bool(old_seq_state.get("ok")) and old_seq_state.get("value") is not None
    if old_ok:
        if seq is None or not is_int(seq) or seq < 0:
            return False
        if seq != old_seq_state["value"] + n_new:
            return False
    else:
        if n_new != 0:
            return False
        if seq is not None:
            return False
    for nid in new_ids:
        num = int(nid.split("_")[1])
        if not (0 <= num < seq):
            return False
    return True


def aggregate_diag(dropped):
    m = {}
    for d in dropped:
        k = (d["reason"], d["target_id"], d["op"], d["category"])
        m[k] = m.get(k, 0) + 1
    out = []
    for k in sorted(m):
        reason, tid, op, cat = k
        out.append({"op": op, "target_id": tid, "reason": reason, "category": cat, "count": m[k]})
    return out


# ---------------------------------------------------------------- 模型调用适配
def _timeout_types():
    types = [TimeoutError, socket.timeout]
    try:
        import requests
        types.append(requests.exceptions.Timeout)
    except Exception:
        pass
    out = []
    for t in types:
        if t not in out:
            out.append(t)
    return tuple(out)


def model_call_adapter(model_caller, inputs, timeout):
    """只做异常类型归一：白名单类型 → HardTimeoutError；其余原样上抛。"""
    try:
        return model_caller(inputs, timeout=timeout)
    except _timeout_types() as e:
        raise HardTimeoutError(str(type(e).__name__)) from e


# ---------------------------------------------------------------- 读快照 / 编排
def read_snapshot(now, lock, state_get):
    with lock:
        ne = normalize_state_list(parse_state_list(state_get("emotions"), "emotions"))
        nt = normalize_state_list(parse_state_list(state_get("emotion_tombstones"), "tombstones"))
        sseq = parse_seq_state(state_get("emotion_seq"))
    meta_e = {"key_source": ne["key_source"], "content_status": ne["content_status"]}
    meta_t = {"key_source": nt["key_source"], "content_status": nt["content_status"]}
    if not ne["ok"] or not nt["ok"]:
        log_event("corrupt", emotion=ne["key_source"] + "/" + str(ne["content_status"]),
                  tombstone=nt["key_source"] + "/" + str(nt["content_status"]))
        return {"ok": False, "status": "CORRUPT", "now": now,
                "e_meta": meta_e, "t_meta": meta_t}
    if ne["was_missing"] or nt["was_missing"]:
        log_event("missing", emotion=ne["was_missing"], tombstone=nt["was_missing"])
    bad = validate_timestamp_window(ne["items"], nt["items"], now)
    if bad is not None:
        log_event("corrupt", reason=bad, stage="first_lock")
        return {"ok": False, "status": "CORRUPT", "now": now,
                "e_meta": meta_e, "t_meta": meta_t}
    _, decayed, decay_tombs, zero_ids = build_view_full(ne["items"], nt["items"], now)
    items_view = [e for e in decayed if e["id"] not in zero_ids]
    tombs_view = clean_tombs_sorted(nt["items"], now)
    return {"ok": True, "items": ne["items"], "tombs": nt["items"], "seq_state": sseq,
            "view": {"items": items_view, "tombstones": tombs_view}, "now": now,
            "e_meta": meta_e, "t_meta": meta_t}


def _rollback_store(store):
    """回滚事务；回滚失败单独记 rollback_failed，不伪装成普通提交失败。"""
    try:
        store.rollback()
        return True
    except Exception:
        log_event("rollback_failed")
        return False


def _abort_tx(store, tx_open, status):
    """统一处理事务开启后的提前返回：
    回滚成功保持原业务状态；回滚失败一律 TX_FAILED + rollback_failed=True。"""
    if not tx_open:
        return {"status": status}
    if not _rollback_store(store):
        return {"status": "TX_FAILED", "rollback_failed": True}
    return {"status": status}


def update_emotions(msg_key, model_caller, state_get=None, persist=None, lock=None,
                    now_fn=time.time, monotonic_fn=time.monotonic, store=None):
    """入口编排。

    两种存储模式：
    - 阶段 1 兼容模式：state_get + persist（persist 自己负责事务提交/回滚）。
    - 阶段 2 SQLite 模式：传 store（提供 get/begin/write/commit/rollback），
      同一连接完成两把锁读取，第二把锁开始前 BEGIN IMMEDIATE，三 key 同事务提交。
    所有异常均被捕获并返回状态，不向调用方抛出。
    """
    lock = lock if lock is not None else EMOTION_LOCK
    store_mode = store is not None
    if store_mode:
        getter = store.get
    else:
        if state_get is None or persist is None:
            return {"status": "ERROR"}
        getter = state_get
    try:
        now = int(now_fn())
        snap = read_snapshot(now, lock, getter)
        if not snap["ok"]:
            return {"status": "CORRUPT"}
        model_state = "OK"
        raw_acts = []
        call_t0 = monotonic_fn()
        try:
            raw_acts = model_call_adapter(model_caller, build_model_inputs(snap), HARD_TIMEOUT_SEC)
        except HardTimeoutError:
            model_state = "CALL_TIMEOUT"
        except Exception:
            model_state = "MODEL_FAILED"
        if model_state == "OK" and (monotonic_fn() - call_t0) > BUDGET_SEC:
            model_state = "CALL_BUDGET_EXCEEDED"
        if model_state != "OK":
            raw_acts = []
        valid, rejected = sanitize_actions(raw_acts) if model_state == "OK" else ([], [])
        with lock:
            tx_open = False
            if store_mode:
                try:
                    store.begin()
                    tx_open = True
                except Exception:
                    log_event("tx_failed", stage="begin")
                    return {"status": "TX_FAILED"}
            try:
                ne = normalize_state_list(parse_state_list(getter("emotions"), "emotions"))
                nt = normalize_state_list(parse_state_list(getter("emotion_tombstones"), "tombstones"))
                if not ne["ok"] or not nt["ok"]:
                    return _abort_tx(store, tx_open, "CORRUPT")
                if validate_timestamp_window(ne["items"], nt["items"], now) is not None:
                    log_event("corrupt", reason="timestamp_window", stage="second_lock")
                    return _abort_tx(store, tx_open, "CORRUPT")
                sseq = parse_seq_state(getter("emotion_seq"))
                _, decayed, decay_tombs, zero_ids = build_view_full(ne["items"], nt["items"], now)
                view = {"items": [e for e in decayed if e["id"] not in zero_ids],
                        "tombstones": clean_tombs_sorted(nt["items"], now)}
                if model_state == "OK" and snapshot_is_stale(snap["view"], view, snap["seq_state"], sseq):
                    model_state = "STALE"
                    valid = []
                    rejected = []
                if model_state == "OK":
                    chosen, refs, news, d0 = deterministic_group_actions(valid)
                    items2, tomb_act, d1, pending = merge_actions(
                        now, msg_key, view["items"], view["tombstones"], chosen, refs, news, sseq)
                else:
                    d0, d1 = [], []
                    chosen, refs, news = [], [], []
                    items2, tomb_act, pending = {e["id"]: copy.deepcopy(e) for e in view["items"]}, [], []
                dropped = d0 + d1 + rejected
                final_tombs, conflict = merge_tombstones(view["tombstones"], decay_tombs, tomb_act, now)
                if conflict:
                    return _abort_tx(store, tx_open, "VALIDATION_FAILED")
                prev_ids = ({e["id"] for e in ne["items"]} | {t["id"] for t in nt["items"]}
                            | {t["id"] for t in view["tombstones"]})
                res = assign_ids(items2, pending, final_tombs, prev_ids, sseq)
                if res is None:
                    return _abort_tx(store, tx_open, "VALIDATION_FAILED")
                final_items, final_seq, new_ids = res
                if not validate_final_state(final_items, final_tombs, final_seq, sseq,
                                            len(new_ids), new_ids, prev_ids):
                    return _abort_tx(store, tx_open, "VALIDATION_FAILED")
                if store_mode:
                    try:
                        store.write(final_items, final_tombs, final_seq)
                        store.commit()
                        tx_open = False
                    except Exception:
                        ok_rb = _rollback_store(store) if tx_open else False
                        log_event("tx_failed", stage="write_or_commit")
                        if not ok_rb:
                            return {"status": "TX_FAILED", "rollback_failed": True}
                        return {"status": "TX_FAILED"}
                else:
                    try:
                        persist(final_items, final_tombs, final_seq)
                    except Exception:
                        log_event("tx_failed", stage="persist")
                        return {"status": "TX_FAILED"}
                log_actions(model_state, aggregate_diag(dropped))
                return {"status": model_state}
            except Exception:
                if tx_open:
                    if not _rollback_store(store):
                        log_event("unexpected_exception")
                        return {"status": "TX_FAILED", "rollback_failed": True}
                raise
    except Exception:
        log_event("unexpected_exception")
        return {"status": "ERROR"}
