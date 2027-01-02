# -*- coding: utf-8 -*-
"""Ophios 线上 server.py 的 Phase 2 情绪接入胶水（默认关闭、隔离数据库）。

设计边界：
- 不修改冻结的 emotion.py / emotion_store.py / 冻结测试；
- 默认 OPHIOS_EMOTION!=1 时不创建运行时、不创建情绪数据库；
- 情绪数据库必须与记忆数据库不是同一路径/同一 inode，重建/迁移/清空不在本模块职责内；
- 入队只在调用方确认用户消息与 AI 消息均已落库后发生；所有异常回退为主聊天原响应；
- 真实供应商适配器必须由代码显式注入；任何环境变量都不能把占位 worker 当成可用供应商；
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from typing import Optional

try:
    from .emotion_chat_adapter import enqueue_after_successful_chat
    from .emotion_runtime import (
        EmotionRuntime,
        RuntimeConfig,
        process_task_with_phase2,
    )
except ImportError:
    from emotion_chat_adapter import enqueue_after_successful_chat
    from emotion_runtime import (
        EmotionRuntime,
        RuntimeConfig,
        process_task_with_phase2,
    )

DEFAULT_DAILY_TOKEN_LIMIT = 50_000


def _env_flag(env, key):
    return str(env.get(key, "0")).strip() == "1"


def _iso_path(path):
    try:
        return os.path.realpath(os.fspath(path))
    except Exception:
        return None


def _same_database(left, right):
    lp, rp = _iso_path(left), _iso_path(right)
    if not lp or not rp:
        return True  # fail-closed on invalid paths
    if lp == rp:
        return True
    try:
        if os.path.exists(lp) and os.path.exists(rp) and os.path.samefile(lp, rp):
            return True
    except OSError:
        return True
    return False


def conservative_token_upper_bound(request):
    """在真实供应商 tokenizer 对齐前使用的保守字节上界，只用于拒绝超限。"""
    raw = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return len(raw.encode("utf-8")) + 32


def init_emotion_db(db_path):
    """只在独立情绪库中创建必要的 state(k,v) 表；不触碰记忆库。"""
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    try:
        con.execute("PRAGMA busy_timeout=10000")
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        con.execute(
            "CREATE TABLE IF NOT EXISTS state("
            "k TEXT PRIMARY KEY, v TEXT)"
        )
        # 独立情绪库首次创建时补齐冻结存储要求的初始三 key；只 INSERT OR IGNORE，
        # 不覆盖任何已有情绪状态，也不触碰记忆库。
        con.execute(
            "INSERT OR IGNORE INTO state(k, v) VALUES('emotions', '[]')"
        )
        con.execute(
            "INSERT OR IGNORE INTO state(k, v) VALUES('emotion_tombstones', '[]')"
        )
        con.execute(
            "INSERT OR IGNORE INTO state(k, v) VALUES('emotion_seq', '0')"
        )
    finally:
        con.close()


@dataclass(frozen=True)
class IntegrationStatus:
    enabled: bool
    reason: Optional[str]
    db_path: Optional[str]
    budget_db_path: Optional[str]


class EmotionServerIntegration:
    def __init__(self, root, memory_db_path, *, env=None, logger=None,
                 model_caller_factory=None, provider_factory_builder=None):
        self.root = os.path.abspath(root)
        self.memory_db_path = os.path.abspath(memory_db_path)
        self.env = dict(os.environ if env is None else env)
        self.logger = logger or (lambda event, reason=None: None)
        self.model_caller_factory = model_caller_factory
        self.provider_factory_builder = provider_factory_builder
        self.runtime = None
        self.enabled = False
        self.reason = None
        self.db_path = None
        self.budget_db_path = None
        self._start_lock = threading.Lock()
        self._initialize()

    def _initialize(self):
        if not _env_flag(self.env, "OPHIOS_EMOTION"):
            self.reason = "disabled_by_flag"
            return
        db_path = self.env.get("OPHIOS_EMOTION_DB") or os.path.join(
            self.root, "ophios_emotion.db")
        db_path = os.path.abspath(db_path)
        budget_db_path = self.env.get("OPHIOS_EMOTION_BUDGET_DB") or db_path
        budget_db_path = os.path.abspath(budget_db_path)
        timezone_name = (self.env.get("OPHIOS_EMOTION_BUDGET_TZ") or "").strip()
        if not timezone_name:
            self.reason = "budget_timezone_not_configured"
            return
        if _same_database(db_path, self.memory_db_path):
            self.reason = "emotion_db_not_isolated"
            return
        if _same_database(budget_db_path, self.memory_db_path):
            self.reason = "budget_db_not_isolated"
            return
        cfg = RuntimeConfig(
            enabled=True,
            db_path=db_path,
            budget_db_path=budget_db_path,
            budget_timezone=timezone_name,
            daily_token_limit=DEFAULT_DAILY_TOKEN_LIMIT,
            queue_size=100,
            workers=1,
            drain_timeout_sec=5.0,
            hard_timeout_sec=60.0,
            max_output_tokens=1024,
            protocol_overhead_tokens=128,
        )
        # 只有调用方显式注入的真实供应商适配器才允许启动。
        # 环境变量（包括 OPHIOS_EMOTION_PROVIDER_READY）不能启用占位 worker。
        if not callable(self.model_caller_factory) and callable(self.provider_factory_builder):
            try:
                built = self.provider_factory_builder(cfg)
                if callable(built):
                    self.model_caller_factory = built
            except Exception:
                self.model_caller_factory = None
        if not callable(self.model_caller_factory):
            self.reason = "provider_adapter_not_configured"
            return
        self.db_path = db_path
        self.budget_db_path = budget_db_path
        try:
            init_emotion_db(db_path)
        except Exception:
            self.reason = "emotion_db_init_failed"
            return
        try:
            self.runtime = EmotionRuntime(cfg, self._process_task, self._log_event)
            self.runtime.start()
            self.enabled = True
            self.reason = None
        except Exception:
            self.runtime = None
            self.reason = "runtime_start_failed"

    def _log_event(self, event, reason=None):
        try:
            self.logger(str(event), None if reason is None else str(reason))
        except Exception:
            pass

    def _process_task(self, task):
        # model_caller_factory 在调用时绑定 task，只向模型提供当前消息与有限上下文。
        return process_task_with_phase2(
            task, db_path=self.db_path, model_caller_factory=self.model_caller_factory)

    def status(self):
        return IntegrationStatus(
            enabled=self.enabled,
            reason=self.reason,
            db_path=self.db_path,
            budget_db_path=self.budget_db_path,
        )

    def on_chat_success(self, *, raw_source, is_call, is_test, test_on, top_level,
                        user_message_saved, assistant_message_saved, message_id,
                        current_message, response=None, finite_context=None):
        """只在主聊天已落库的成功分支调用；无论任何异常都返回原响应。"""
        if not self.enabled or self.runtime is None:
            return response
        try:
            context = {
                "raw_source": raw_source,
                "is_call": is_call,
                "is_test": is_test,
                "test_on": test_on,
                "top_level": top_level,
                "main_success": True,
                "user_message_saved": user_message_saved,
                "assistant_message_saved": assistant_message_saved,
                "message_id": message_id,
                "already_enqueued": False,
                "current_message": current_message,
                "finite_context": finite_context or [],
                "response": response,
            }
            return enqueue_after_successful_chat(self.runtime, context, response)
        except Exception:
            return response

    def close(self):
        try:
            if self.runtime is not None:
                self.runtime.close()
        except Exception:
            pass


_BRIDGES = {}
_BRIDGES_LOCK = threading.Lock()


def _resolve_provider_factory(provider_factory_getter):
    """代码级 provider 工厂解析；任何异常或非 callable 一律视为未配置。"""
    try:
        if not callable(provider_factory_getter):
            return None
        factory = provider_factory_getter()
        return factory if callable(factory) else None
    except Exception:
        return None


def _get_bridge(root, memory_db_path, logger=None, model_caller_factory=None,
                provider_factory_builder=None):
    key = (os.path.realpath(root), os.path.realpath(memory_db_path))
    with _BRIDGES_LOCK:
        bridge = _BRIDGES.get(key)
        injectable = callable(model_caller_factory) or callable(provider_factory_builder)
        if bridge is not None and not injectable:
            # fail-closed: getter 异常/不可调用时不能继续沿用旧的启用缓存。
            if bridge.enabled:
                bridge.close()
                bridge = None
        if bridge is not None and (not bridge.enabled
                                   and bridge.reason == "provider_adapter_not_configured"
                                   and injectable):
            bridge.close()
            bridge = None
        if bridge is None:
            bridge = EmotionServerIntegration(
                root, memory_db_path, logger=logger,
                model_caller_factory=model_caller_factory,
                provider_factory_builder=provider_factory_builder)
            _BRIDGES[key] = bridge
        return bridge


def server_chat_success(root, memory_db_path, *, response=None, logger=None,
                        provider_factory_getter=None, **kwargs):
    """供 server.py 成功分支调用的安全入口；始终返回 response，不抛出。"""
    try:
        factory = _resolve_provider_factory(provider_factory_getter)
        bridge = _get_bridge(root, memory_db_path, logger=logger,
                             provider_factory_builder=factory)
        return bridge.on_chat_success(response=response, **kwargs)
    except Exception:
        return response


def close_server_integration(root, memory_db_path):
    try:
        key = (os.path.realpath(root), os.path.realpath(memory_db_path))
        with _BRIDGES_LOCK:
            bridge = _BRIDGES.pop(key, None)
        if bridge is not None:
            bridge.close()
    except Exception:
        pass


def integration_status(root, memory_db_path, logger=None, provider_factory_getter=None):
    factory = _resolve_provider_factory(provider_factory_getter)
    bridge = _get_bridge(root, memory_db_path, logger=logger,
                         provider_factory_builder=factory)
    return bridge.status()
