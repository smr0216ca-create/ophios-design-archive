# -*- coding: utf-8 -*-
"""Phase 2 共用主聊天请求的情绪接入测试（无第二次模型调用）。"""
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

PHASE2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PHASE2))

import emotion_shared_chat as shared
from emotion_budget import BudgetLedger
from emotion_runtime import budget_day_key


def _env(tmp_path, **overrides):
    env = {
        "OPHIOS_EMOTION": "1",
        "OPHIOS_EMOTION_DB": str(tmp_path / "ophios_emotion.db"),
        "OPHIOS_EMOTION_BUDGET_DB": str(tmp_path / "ophios_emotion.db"),
        "OPHIOS_EMOTION_BUDGET_TZ": "Asia/Shanghai",
    }
    env.update(overrides)
    return env


def _messages():
    return [
        {"role": "system", "content": "existing system"},
        {"role": "assistant", "content": "上一轮回复"},
        {"role": "user", "content": "今天有点累"},
    ]


def _block(actions):
    return (shared.EMOTION_BLOCK_START
            + json.dumps({"actions": actions}, ensure_ascii=False)
            + shared.EMOTION_BLOCK_END)


def test_default_disabled_creates_nothing_and_never_injects(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    report = {}
    ctx = shared.prepare_chat(
        tmp_path, memory_db, query="hi", tag="main", message_id=1,
        max_tokens=500, env={"OPHIOS_EMOTION": "0"}, report=report)
    assert ctx is None
    assert report["status"] == "disabled_by_flag"
    assert not (tmp_path / "ophios_emotion.db").exists()
    assert hashlib.sha256(memory_db.read_bytes()).hexdigest() == hashlib.sha256(b"memory").hexdigest()
    msgs = _messages()
    before = json.dumps(msgs, ensure_ascii=False)
    shared.inject_messages(msgs, ctx)
    assert json.dumps(msgs, ensure_ascii=False) == before


def test_shared_request_injects_current_state_and_persists_actions(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    before_memory = hashlib.sha256(memory_db.read_bytes()).hexdigest()
    env = _env(tmp_path)
    report = {}
    ctx = shared.prepare_chat(
        tmp_path, memory_db, query="今天有点累", tag="main",
        message_id=101, max_tokens=500, env=env, report=report)
    assert ctx is not None and report["status"] == "prepared"
    assert report["reserved"] > 0
    assert "当前没有明显活跃情绪" in ctx["prompt"]
    assert "同一请求的情绪更新输出要求" in ctx["prompt"]
    # 请求前只预扣，尚未写情绪内容
    ledger = BudgetLedger(env["OPHIOS_EMOTION_BUDGET_DB"])
    day = budget_day_key(env["OPHIOS_EMOTION_BUDGET_TZ"])
    assert ledger.used_tokens(day) == report["reserved"]

    msgs = _messages()
    shared.inject_messages(msgs, ctx)
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"].startswith("今天有点累\n\n")
    assert "同一请求的情绪更新输出要求" in msgs[-1]["content"]
    # 原有历史消息不被改写；只追加到本轮 user 消息
    assert msgs[0]["content"] == "existing system"
    assert msgs[1]["content"] == "上一轮回复"

    reply = "我在。\n[VOICE] 别硬撑，先歇一会儿"
    action = {"op": "add_new", "kind": "疲惫", "valence": -0.4,
              "confidence": 0.8, "cause": "用户说今天有点累"}
    raw = reply + "\n" + _block([action])
    report2 = {}
    cleaned = shared.finish_chat(
        tmp_path, memory_db, ctx, raw, report=report2)
    assert cleaned == reply
    assert shared.EMOTION_BLOCK_START not in cleaned
    assert "[VOICE]" in cleaned
    assert report2["status"] == "applied"
    assert report2["result"] == "OK"
    assert report2["actions"] == 1
    # 只结算情绪相关增量 Token，不按整段主聊天历史扣费；且不超过预扣。
    used = ledger.used_tokens(day)
    assert report2["settled"] == used
    assert used > 0 and used <= report["reserved"]
    con = sqlite3.connect(env["OPHIOS_EMOTION_BUDGET_DB"])
    try:
        row = con.execute(
            "SELECT state, actual_tokens FROM budget_requests WHERE request_id=?",
            (ctx["reservation_id"],)).fetchone()
    finally:
        con.close()
    assert row == ("settled", used)
    # 独立情绪库已保存，原有记忆库完全未变
    con = sqlite3.connect(env["OPHIOS_EMOTION_DB"])
    try:
        raw_state = con.execute("SELECT v FROM state WHERE k='emotions'").fetchone()[0]
    finally:
        con.close()
    saved = json.loads(raw_state)
    assert len(saved) == 1 and saved[0]["kind"] == "疲惫"
    assert saved[0]["intensity"] == 1
    assert hashlib.sha256(memory_db.read_bytes()).hexdigest() == before_memory

    # 下一轮请求前读取到的状态包含上一轮形成且持久化的情绪，实际影响下一次生成。
    report3 = {}
    ctx2 = shared.prepare_chat(
        tmp_path, memory_db, query="还在吗", tag="main",
        message_id=102, max_tokens=500, env=env, report=report3)
    assert ctx2 is not None
    assert "当前没有明显活跃情绪" not in ctx2["prompt"]
    assert "kind=疲惫" in ctx2["prompt"]
    assert "id=evt_0000" in ctx2["prompt"]

    # 同一请求继续产生 strengthen，强度变化保存供后续使用。
    target_id = saved[0]["id"]
    raw2 = "嗯，我在。\n" + _block([
        {"op": "strengthen", "target_id": target_id}])
    report4 = {}
    cleaned2 = shared.finish_chat(
        tmp_path, memory_db, ctx2, raw2, report=report4)
    assert cleaned2 == "嗯，我在。"
    assert report4["status"] == "applied"
    con = sqlite3.connect(env["OPHIOS_EMOTION_DB"])
    try:
        saved2 = json.loads(con.execute(
            "SELECT v FROM state WHERE k='emotions'").fetchone()[0])
    finally:
        con.close()
    assert saved2[0]["intensity"] == 2
    assert saved2[0]["rev"] == 2


def test_budget_exhaustion_skips_emotion_without_blocking_chat(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    ledger = BudgetLedger(env["OPHIOS_EMOTION_BUDGET_DB"])
    day = budget_day_key(env["OPHIOS_EMOTION_BUDGET_TZ"])
    ledger.reserve(day, 50_000)
    report = {}
    ctx = shared.prepare_chat(
        tmp_path, memory_db, query="hi", tag="main", message_id=1,
        max_tokens=500, env=env, report=report)
    assert ctx is None
    assert report["status"] == "budget_rejected"
    assert report["reason"] == "budget_exhausted"
    msgs = _messages()
    before = json.dumps(msgs, ensure_ascii=False)
    shared.inject_messages(msgs, ctx)
    assert json.dumps(msgs, ensure_ascii=False) == before
    # 主聊天仍可正常调用自己的模型并返回正文（本模块不调用模型，也不注入）
    assert msgs[-1]["content"] == "今天有点累"


def test_missing_or_malformed_block_marks_unknown_and_never_retries(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    day = budget_day_key(env["OPHIOS_EMOTION_BUDGET_TZ"])
    ledger = BudgetLedger(env["OPHIOS_EMOTION_BUDGET_DB"])

    # 1) 没输出隐藏区块：原样保留正文，预留保持 unknown（不退款、不重试）
    report = {}
    ctx = shared.prepare_chat(tmp_path, memory_db, query="hi", tag="main",
                              message_id=11, max_tokens=500, env=env, report=report)
    raw = "正常回复，没有区块"
    out = shared.finish_chat(tmp_path, memory_db, ctx, raw, report=report)
    assert out == raw
    assert report["status"] == "emotion_block_missing"
    con = sqlite3.connect(env["OPHIOS_EMOTION_BUDGET_DB"])
    try:
        st = con.execute("SELECT state, actual_tokens FROM budget_requests WHERE request_id=?",
                         (ctx["reservation_id"],)).fetchone()
    finally:
        con.close()
    assert st == ("unknown", None)
    assert ledger.used_tokens(day) == ctx["reserved"]

    # 2) 区块 JSON 损坏：剥离区块保留回复正文，预留 unknown，不写情绪
    report2 = {}
    ctx2 = shared.prepare_chat(tmp_path, memory_db, query="hi2", tag="main",
                               message_id=12, max_tokens=500, env=env, report=report2)
    raw2 = ("正常回复\n" + shared.EMOTION_BLOCK_START
            + "{not json" + shared.EMOTION_BLOCK_END)
    out2 = shared.finish_chat(tmp_path, memory_db, ctx2, raw2, report=report2)
    assert out2 == "正常回复"
    assert report2["status"] == "emotion_block_invalid_json"
    con = sqlite3.connect(env["OPHIOS_EMOTION_BUDGET_DB"])
    try:
        st2 = con.execute("SELECT state FROM budget_requests WHERE request_id=?",
                          (ctx2["reservation_id"],)).fetchone()
    finally:
        con.close()
    assert st2 == ("unknown",)

    # 3) 有开始标记无结束标记：不把内部区块泄露给用户
    report3 = {}
    ctx3 = shared.prepare_chat(tmp_path, memory_db, query="hi3", tag="main",
                               message_id=13, max_tokens=500, env=env, report=report3)
    raw3 = "回复正文\n" + shared.EMOTION_BLOCK_START + '{"actions":[]}'
    out3 = shared.finish_chat(tmp_path, memory_db, ctx3, raw3, report=report3)
    assert out3 == "回复正文"
    assert report3["status"] == "emotion_block_unterminated"


def test_isolation_and_missing_timezone_fail_closed(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    before = hashlib.sha256(memory_db.read_bytes()).hexdigest()
    env = _env(tmp_path)
    env["OPHIOS_EMOTION_DB"] = str(memory_db)
    report = {}
    assert shared.prepare_chat(tmp_path, memory_db, query="hi", tag="main",
                               message_id=1, max_tokens=500, env=env, report=report) is None
    assert report["status"] == "emotion_db_not_isolated"
    env2 = _env(tmp_path)
    env2.pop("OPHIOS_EMOTION_BUDGET_TZ")
    report2 = {}
    assert shared.prepare_chat(tmp_path, memory_db, query="hi", tag="main",
                               message_id=1, max_tokens=500, env=env2, report=report2) is None
    assert report2["status"] == "budget_timezone_not_configured"
    assert hashlib.sha256(memory_db.read_bytes()).hexdigest() == before


def test_internal_prompts_and_test_channel_skip_shared_emotion(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    for kwargs, expected in [
        ({"tag": "search", "message_id": 1}, "skipped_tag"),
        ({"tag": "main", "message_id": 1, "is_test": True}, "skipped_test"),
        ({"tag": "main", "message_id": None}, "skipped_message_id"),
    ]:
        report = {}
        assert shared.prepare_chat(
            tmp_path, memory_db, query="x", max_tokens=500,
            env=env, report=report, **kwargs) is None
        assert report["status"] == expected


def test_abort_releases_no_refund_and_does_not_raise(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    day = budget_day_key(env["OPHIOS_EMOTION_BUDGET_TZ"])
    ctx = shared.prepare_chat(tmp_path, memory_db, query="hi", tag="main",
                              message_id=1, max_tokens=500, env=env)
    shared.abort_chat(tmp_path, memory_db, ctx)
    ledger = BudgetLedger(env["OPHIOS_EMOTION_BUDGET_DB"])
    assert ledger.used_tokens(day) == ctx["reserved"]
    shared.abort_chat(tmp_path, memory_db, None)


def test_apply_failure_does_not_change_visible_reply(tmp_path, monkeypatch):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    ctx = shared.prepare_chat(tmp_path, memory_db, query="hi", tag="main",
                              message_id=1, max_tokens=500, env=env)
    import emotion
    monkeypatch.setattr(emotion, "update_emotions",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db fail")))
    report = {}
    raw = "回复正常\n" + _block([{"op": "add_new", "kind": "开心",
                                 "valence": 0.5, "confidence": 0.9, "cause": "测试"}])
    cleaned = shared.finish_chat(tmp_path, memory_db, ctx, raw, report=report)
    assert cleaned == "回复正常"
    assert report["status"] == "apply_failed"
    # 预留已经按实际结算，不因存储失败退回额度
    con = sqlite3.connect(env["OPHIOS_EMOTION_BUDGET_DB"])
    try:
        st = con.execute("SELECT state FROM budget_requests WHERE request_id=?",
                         (ctx["reservation_id"],)).fetchone()
    finally:
        con.close()
    assert st == ("settled",)


def test_budget_reservation_uses_main_max_tokens_and_can_never_be_exceeded(tmp_path):
    """预扣覆盖整个主输出上限；情绪区块再长，结算也不会超过预扣或突破每日上限。"""
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    ctx = shared.prepare_chat(
        tmp_path, memory_db, query="hi", tag="main", message_id=77,
        max_tokens=50, env=env)
    assert ctx is not None
    assert ctx["max_tokens"] == 50
    assert ctx["reserved"] == ctx["input_upper"] + 50 + shared.PROTOCOL_OVERHEAD_TOKENS
    # 构造超长隐藏区块：字节上界远超过主 max_tokens。
    actions = [{"op": "add_new", "kind": "情绪" * 8, "valence": 0.1,
                "confidence": 0.5, "cause": "原因" * 80} for _ in range(20)]
    raw = "回复正文\n" + _block(actions)
    report = {}
    out = shared.finish_chat(tmp_path, memory_db, ctx, raw, report=report)
    assert out == "回复正文"
    assert report["status"] == "applied"
    assert report["settled"] <= ctx["reserved"]
    # 情绪输出按主 max_tokens 封顶，不会因模型输出更长区块而突破预扣。
    assert report["settled"] == ctx["input_upper"] + 50
    ledger = BudgetLedger(env["OPHIOS_EMOTION_BUDGET_DB"])
    day = budget_day_key(env["OPHIOS_EMOTION_BUDGET_TZ"])
    assert ledger.used_tokens(day) == report["settled"]
    con = sqlite3.connect(env["OPHIOS_EMOTION_BUDGET_DB"])
    try:
        blocked = con.execute(
            "SELECT COALESCE(MAX(blocked),0) FROM budget_days WHERE day_key=?",
            (day,)).fetchone()[0]
    finally:
        con.close()
    assert blocked == 0


def test_invalid_max_tokens_fails_closed_before_reservation(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _env(tmp_path)
    for bad in (None, 0, -1, True, "500"):
        report = {}
        assert shared.prepare_chat(
            tmp_path, memory_db, query="hi", tag="main",
            message_id=1, max_tokens=bad, env=env, report=report) is None
        assert report["status"] == "invalid_max_tokens"
    assert not (tmp_path / "ophios_emotion.db").exists()
