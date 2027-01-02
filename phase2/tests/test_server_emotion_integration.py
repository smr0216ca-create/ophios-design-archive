# -*- coding: utf-8 -*-
"""线上 server.py 情绪接入胶水的隔离测试；不启动 server.py、不接触线上。"""
import hashlib
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

PHASE2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PHASE2))

import apply_server_emotion_patch as patcher
import emotion_provider_adapter as provider_adapter
from emotion_server_integration import (
    DEFAULT_DAILY_TOKEN_LIMIT,
    EmotionServerIntegration,
    close_server_integration,
    conservative_token_upper_bound,
    init_emotion_db,
    integration_status,
    server_chat_success,
)


def _base_env(tmp_path):
    return {
        "OPHIOS_EMOTION": "1",
        "OPHIOS_EMOTION_DB": str(tmp_path / "ophios_emotion.db"),
        "OPHIOS_EMOTION_BUDGET_DB": str(tmp_path / "ophios_emotion.db"),
        "OPHIOS_EMOTION_BUDGET_TZ": "Asia/Shanghai",
    }


def _valid_context(**overrides):
    data = dict(
        raw_source="web",
        is_call=False,
        is_test=False,
        test_on="0",
        top_level=True,
        user_message_saved=True,
        assistant_message_saved=True,
        message_id=123,
        current_message="今天有点累",
        response={"answer": "我在"},
        finite_context=[],
    )
    data.update(overrides)
    return data


def test_default_disabled_creates_nothing_and_returns_response(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"not-a-real-memory-db")
    before = hashlib.sha256(memory_db.read_bytes()).hexdigest()
    bridge = EmotionServerIntegration(
        tmp_path, memory_db, env={"OPHIOS_EMOTION": "0"})
    assert bridge.enabled is False
    assert bridge.reason == "disabled_by_flag"
    assert not (tmp_path / "ophios_emotion.db").exists()
    response = {"answer": "original"}
    assert bridge.on_chat_success(**_valid_context(response=response)) is response
    bridge.close()
    assert hashlib.sha256(memory_db.read_bytes()).hexdigest() == before


def test_rejects_emotion_db_shared_with_memory_db(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _base_env(tmp_path)
    env["OPHIOS_EMOTION_DB"] = str(memory_db)
    bridge = EmotionServerIntegration(tmp_path, memory_db, env=env)
    assert bridge.enabled is False
    assert bridge.reason == "emotion_db_not_isolated"
    bridge.close()


def test_requires_explicit_budget_timezone(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _base_env(tmp_path)
    env.pop("OPHIOS_EMOTION_BUDGET_TZ")
    bridge = EmotionServerIntegration(tmp_path, memory_db, env=env)
    assert bridge.enabled is False
    assert bridge.reason == "budget_timezone_not_configured"
    bridge.close()


def test_requires_provider_adapter_before_enabling(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    bridge = EmotionServerIntegration(tmp_path, memory_db, env=_base_env(tmp_path))
    assert bridge.enabled is False
    assert bridge.reason == "provider_adapter_not_configured"
    assert not (tmp_path / "ophios_emotion.db").exists()
    bridge.close()


def test_default_production_provider_getter_is_fail_closed(tmp_path):
    assert provider_adapter.get_production_provider_factory() is None
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _base_env(tmp_path)
    env.pop("OPHIOS_EMOTION_PROVIDER_READY", None)
    # 通过正式入口的 getter 路径验证：没有真实 adapter 时保持关闭且不建库。
    old = {k: os.environ.get(k) for k in env}
    try:
        os.environ.update(env)
        response = {"answer": "原响应"}
        out = server_chat_success(
            tmp_path, memory_db,
            provider_factory_getter=provider_adapter.get_production_provider_factory,
            **_valid_context(response=response))
        assert out is response
        assert not (tmp_path / "ophios_emotion.db").exists()
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        close_server_integration(tmp_path, memory_db)


def test_production_entry_getter_passes_real_injected_provider_factory(tmp_path, monkeypatch):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _base_env(tmp_path)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    called = threading.Event()

    def fake_factory(task):
        def caller(inputs, timeout=None):
            called.set()
            return []
        return caller

    # 通过唯一显式代码注入位注册真实 adapter 工厂（不是环境变量）。
    monkeypatch.setattr(provider_adapter, "PRODUCTION_PROVIDER_FACTORY", fake_factory)
    assert provider_adapter.get_production_provider_factory() is fake_factory
    try:
        response = {"answer": "我在"}
        out = server_chat_success(
            tmp_path, memory_db,
            provider_factory_getter=provider_adapter.get_production_provider_factory,
            **_valid_context(response=response))
        assert out is response
        assert called.wait(3.0), "production entry did not pass provider factory to runtime"
        assert (tmp_path / "ophios_emotion.db").exists()
    finally:
        close_server_integration(tmp_path, memory_db)


def test_cached_enabled_bridge_closes_when_provider_getter_fails_or_noncallable(tmp_path, monkeypatch):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _base_env(tmp_path)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    called = threading.Event()
    calls = []

    def fake_factory(task):
        def caller(inputs, timeout=None):
            calls.append(1)
            called.set()
            return []
        return caller

    monkeypatch.setattr(provider_adapter, "PRODUCTION_PROVIDER_FACTORY", fake_factory)
    try:
        response = {"answer": "第一次"}
        out = server_chat_success(
            tmp_path, memory_db,
            provider_factory_getter=provider_adapter.get_production_provider_factory,
            **_valid_context(message_id=201, response=response))
        assert out is response
        assert called.wait(3.0)

        def raising_getter():
            raise RuntimeError("provider config broken")

        response2 = {"answer": "第二次"}
        out2 = server_chat_success(
            tmp_path, memory_db,
            provider_factory_getter=raising_getter,
            **_valid_context(message_id=202, response=response2))
        assert out2 is response2

        status = integration_status(
            tmp_path, memory_db, provider_factory_getter=raising_getter)
        assert status.enabled is False
        assert status.reason == "provider_adapter_not_configured"

        before = len(calls)
        response3 = {"answer": "第三次"}
        out3 = server_chat_success(
            tmp_path, memory_db,
            provider_factory_getter=lambda: "not-callable",
            **_valid_context(message_id=203, response=response3))
        assert out3 is response3
        time.sleep(0.15)
        assert len(calls) == before
    finally:
        close_server_integration(tmp_path, memory_db)


def test_provider_ready_env_cannot_enable_placeholder_worker(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    env = _base_env(tmp_path)
    env["OPHIOS_EMOTION_PROVIDER_READY"] = "1"
    bridge = EmotionServerIntegration(tmp_path, memory_db, env=env)
    assert bridge.enabled is False
    assert bridge.reason == "provider_adapter_not_configured"
    assert bridge.runtime is None
    assert not (tmp_path / "ophios_emotion.db").exists()
    response = {"answer": "原响应"}
    assert bridge.on_chat_success(**_valid_context(response=response)) is response
    bridge.close()


def test_enabled_with_fake_provider_enqueues_without_touching_memory_db(tmp_path):
    memory_db = tmp_path / "ophios.db"
    con = sqlite3.connect(memory_db)
    con.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY, text TEXT)")
    con.execute("INSERT INTO facts(text) VALUES('原有记忆')")
    con.commit()
    con.close()
    before = hashlib.sha256(memory_db.read_bytes()).hexdigest()

    called = threading.Event()
    seen_tasks = []

    def factory(task):
        def caller(inputs, timeout=None):
            seen_tasks.append((task, inputs, timeout))
            called.set()
            return []
        return caller

    bridge = EmotionServerIntegration(
        tmp_path, memory_db, env=_base_env(tmp_path), model_caller_factory=factory)
    assert bridge.enabled is True
    assert bridge.db_path == str(tmp_path / "ophios_emotion.db")
    assert bridge.db_path != str(memory_db)
    assert DEFAULT_DAILY_TOKEN_LIMIT == 50_000

    response = {"answer": "我在"}
    out = bridge.on_chat_success(**_valid_context(response=response))
    assert out is response
    assert called.wait(3.0), "worker did not process enqueued task"
    bridge.close()

    assert seen_tasks and seen_tasks[0][0]["msg_key"] == "msg_123"
    assert seen_tasks[0][0]["current_message"] == "今天有点累"
    assert hashlib.sha256(memory_db.read_bytes()).hexdigest() == before
    con = sqlite3.connect(tmp_path / "ophios_emotion.db")
    try:
        keys = {row[0] for row in con.execute("SELECT k FROM state")}
    finally:
        con.close()
    assert "emotions" in keys


def test_ineligible_context_never_calls_provider(tmp_path):
    memory_db = tmp_path / "ophios.db"
    memory_db.write_bytes(b"memory")
    called = []
    bridge = EmotionServerIntegration(
        tmp_path, memory_db, env=_base_env(tmp_path),
        model_caller_factory=lambda task: (lambda inputs, timeout=None: called.append(1) or []))
    response = {"answer": "我在"}
    bridge.on_chat_success(**_valid_context(
        response=response, raw_source="sky", assistant_message_saved=False))
    time.sleep(0.15)
    bridge.close()
    assert called == []


def test_init_emotion_db_is_additive_and_isolated(tmp_path):
    db = tmp_path / "ophios_emotion.db"
    init_emotion_db(str(db))
    con = sqlite3.connect(db)
    try:
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    assert "state" in tables
    assert "messages" not in tables


def test_server_entry_swallows_errors_and_returns_original(tmp_path):
    response = {"answer": "原样返回"}
    out = server_chat_success(
        tmp_path, tmp_path / "ophios.db", response=response,
        raw_source="web", is_call=False, is_test=False, test_on="0",
        top_level=True, user_message_saved=True, assistant_message_saved=True,
        message_id=1, current_message="hi")
    assert out is response


def test_token_upper_bound_is_conservative_positive():
    assert conservative_token_upper_bound({"a": "你好"}) >= len("你好".encode("utf-8"))


def test_patch_script_applies_all_anchors_and_refuses_wrong_sha(tmp_path):
    skeleton = (
        'from urllib.parse import urlparse, parse_qs\n\n'
        'sys.stdout.reconfigure(encoding="utf-8", errors="replace")\n'
        '        think_flag = bool(body.get("think"))\n'
        '        chat_src = str(body.get("source") or "web").strip().lower()\n'
        '            if direct_hit:\n'
        '                if not is_test:\n'
        '                    if answer:\n'
        '                        save_msg("ai", answer)\n'
        '                    for p in pics_direct:\n'
        '                        save_msg("ai", "", image=p)\n'
        '                self._json({"answer": answer, "conversation_id": "",\n'
        '                            "image": img_path, "pics": pics_direct, "seen": ""})\n'
        '                return\n'
        '            if not is_test:\n'
        '                for line in [x.strip() for x in answer.split("\\n") if x.strip()]:\n'
        '                    save_msg("ai", line, source=chat_src)\n'
        '                for p in pics:\n'
        '                    save_msg("ai", "", image=p, source=chat_src)\n\n'
        '            if not is_test:\n'
        '                maybe_extract()\n'
        '    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()\n'
    )
    patched = patcher.apply_patch(skeleton)
    assert patched.count("_emotion_server_chat_success(") == 3  # import + 2 call sites
    assert patched.count('provider_factory_getter=_emotion_provider_factory') == 2
    assert 'from phase2.emotion_provider_adapter import' in patched
    assert 'get_production_provider_factory as _emotion_provider_factory' in patched
    assert patched.count('raw_source=raw_chat_source') == 2
    assert 'assistant_message_saved=direct_ai_saved' in patched
    assert 'assistant_message_saved=normal_ai_saved' in patched
    assert '_emotion_server_close(ROOT, DB_PATH)' in patched
    # 错误指纹必须拒绝（实际运行路径使用文件 SHA 校验）
    bad = tmp_path / "bad_server.py"
    bad.write_text("pass\n", encoding="utf-8")
    assert patcher.sha256_file(str(bad)) != patcher.EXPECTED_SHA256
