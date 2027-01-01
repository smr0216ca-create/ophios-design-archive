# -*- coding: utf-8 -*-
"""Ophios Phase 2 隔离接入运行时。

此模块不挂接 server.py/QQ bridge，不配置供应商，不默认启用。
生产参数不完整时 fail-closed；任何情绪侧异常不得传播到主聊天请求线程。
"""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

try:
    from .emotion_budget import BudgetError, BudgetLedger
except ImportError:
    from emotion_budget import BudgetError, BudgetLedger


class EmotionRuntimeError(RuntimeError):
    pass


class ModelCallError(EmotionRuntimeError):
    pass


class ChildTimeout(TimeoutError):
    pass


@dataclass(frozen=True)
class RuntimeConfig:
    enabled: bool = False
    db_path: Optional[str] = None
    budget_db_path: Optional[str] = None
    budget_timezone: Optional[str] = None
    daily_token_limit: int = 50_000
    queue_size: int = 100
    workers: int = 1
    drain_timeout_sec: float = 5.0
    hard_timeout_sec: float = 60.0
    max_output_tokens: int = 1024
    protocol_overhead_tokens: int = 128
    max_stdin_bytes: int = 128 * 1024
    max_stdout_bytes: int = 64 * 1024
    max_stderr_bytes: int = 16 * 1024

    @classmethod
    def from_env(cls):
        # No implicit timezone default: budget calls remain disabled until explicit.
        return cls(
            enabled=os.environ.get("OPHIOS_EMOTION", "0") == "1",
            db_path=os.environ.get("OPHIOS_EMOTION_DB"),
            budget_db_path=os.environ.get("OPHIOS_EMOTION_BUDGET_DB"),
            budget_timezone=os.environ.get("OPHIOS_EMOTION_BUDGET_TZ"),
        )


def budget_day_key(timezone_name: str, now: Optional[datetime] = None) -> str:
    if not timezone_name:
        raise BudgetError("budget_timezone_not_configured")
    try:
        zone = ZoneInfo(timezone_name)
    except Exception as exc:
        raise BudgetError("budget_timezone_invalid") from exc
    instant = now.astimezone(zone) if now is not None else datetime.now(zone)
    return instant.date().isoformat()


def should_ingest(*, raw_source, is_call, is_test, test_on, top_level,
                  success_path, message_id, already_enqueued=False) -> bool:
    """严格使用未归一化 source；过滤异常/未知值一律拒绝。"""
    try:
        return (
            isinstance(raw_source, str)
            and raw_source in ("web", "qq")
            and is_call is False
            and is_test is False
            and test_on != "1"
            and top_level is True
            and success_path is True
            and type(message_id) is int
            and message_id > 0
            and already_enqueued is False
        )
    except Exception:
        return False


def make_msg_key(message_id: int) -> str:
    if type(message_id) is not int or message_id <= 0:
        raise ValueError("invalid_message_id")
    return "msg_%d" % message_id


class BoundedTaskQueue:
    """best-effort 有界队列；pending/in-flight 去重仅限本进程内存。"""
    def __init__(self, maxsize=100):
        if type(maxsize) is not int or maxsize <= 0:
            raise ValueError("invalid_queue_size")
        self.queue = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._pending = set()
        self.dropped_full = 0

    def put_nowait(self, task) -> bool:
        key = task.get("msg_key") if isinstance(task, dict) else None
        if not isinstance(key, str) or not key:
            return False
        with self._lock:
            if key in self._pending:
                return False
            self._pending.add(key)
            try:
                self.queue.put_nowait(task)
                return True
            except queue.Full:
                self._pending.discard(key)
                self.dropped_full += 1
                return False
            except Exception:
                self._pending.discard(key)
                return False

    def get(self, timeout=None):
        return self.queue.get(timeout=timeout)

    def complete(self, task):
        key = task.get("msg_key") if isinstance(task, dict) else None
        with self._lock:
            if key:
                self._pending.discard(key)
        self.queue.task_done()

    def pending(self):
        with self._lock:
            return frozenset(self._pending)


def _terminate_process_group(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass


def run_child(command, request_obj, *, timeout=60.0,
              max_stdin_bytes=128 * 1024, max_stdout_bytes=64 * 1024,
              max_stderr_bytes=16 * 1024, popen_factory=subprocess.Popen):
    """运行隔离子进程；Popen 返回后开始计时，双管道并发排空且分别限长。"""
    if not isinstance(command, (list, tuple)) or not command:
        raise ModelCallError("child_command_not_configured")
    payload = json.dumps(request_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > max_stdin_bytes:
        raise ModelCallError("stdin_limit_exceeded")

    try:
        proc = popen_factory(
            list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
    except Exception as exc:
        raise ModelCallError("child_start_failed") from exc

    # Popen 成功返回这一刻才开始 60 秒硬超时计时。
    deadline = time.monotonic() + timeout
    output = {"stdout": bytearray(), "stderr": bytearray()}
    byte_counts = {"stdout": 0, "stderr": 0}
    exceeded = threading.Event()
    writer_failed = threading.Event()

    def drain(name, stream, limit):
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    return
                byte_counts[name] += len(chunk)
                if byte_counts[name] > limit:
                    exceeded.set()
                    return
                if name == "stdout":
                    output[name].extend(chunk)
                # stderr 内容刻意丢弃，不保留、不记录。
        except Exception:
            exceeded.set()

    def write_stdin():
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except Exception:
            writer_failed.set()
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    readers = [
        threading.Thread(target=drain, args=("stdout", proc.stdout, max_stdout_bytes), daemon=True),
        threading.Thread(target=drain, args=("stderr", proc.stderr, max_stderr_bytes), daemon=True),
    ]
    writer = threading.Thread(target=write_stdin, daemon=True)
    for thread in readers:
        thread.start()
    writer.start()

    timed_out = False
    while proc.poll() is None:
        if exceeded.is_set() or writer_failed.is_set():
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(0.01)

    if proc.poll() is None and (timed_out or exceeded.is_set() or writer_failed.is_set()):
        _terminate_process_group(proc)
    else:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc)

    writer.join(timeout=1.0)
    for thread in readers:
        thread.join(timeout=1.0)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream:
                stream.close()
        except Exception:
            pass

    if timed_out:
        raise ChildTimeout("hard_timeout")
    if exceeded.is_set():
        raise ModelCallError("child_output_limit_exceeded")
    if writer_failed.is_set():
        raise ModelCallError("child_stdin_failed")
    if any(thread.is_alive() for thread in readers) or writer.is_alive():
        _terminate_process_group(proc)
        raise ModelCallError("child_pipe_cleanup_failed")
    if proc.returncode != 0:
        raise ModelCallError("child_nonzero_exit")
    try:
        result = json.loads(bytes(output["stdout"]).decode("utf-8"))
    except Exception as exc:
        raise ModelCallError("child_invalid_json") from exc
    if not isinstance(result, dict):
        raise ModelCallError("child_invalid_schema")
    return result


class BudgetedModelCaller:
    """阶段2 model_caller wrapper：真实 inputs → 计数 → 预扣 → 子进程 → 结算。"""
    def __init__(self, *, ledger: BudgetLedger, day_key: str,
                 request_builder: Callable, token_counter: Callable,
                 child_command, max_output_tokens=1024, protocol_overhead_tokens=128,
                 timeout=60.0, runner=run_child, max_stdin_bytes=128 * 1024,
                 max_stdout_bytes=64 * 1024, max_stderr_bytes=16 * 1024):
        if token_counter is None or request_builder is None:
            raise ValueError("token_counter_and_request_builder_required")
        self.ledger = ledger
        self.day_key = day_key
        self.request_builder = request_builder
        self.token_counter = token_counter
        self.child_command = child_command
        self.max_output_tokens = max_output_tokens
        self.protocol_overhead_tokens = protocol_overhead_tokens
        self.timeout = timeout
        self.runner = runner
        self.max_stdin_bytes = max_stdin_bytes
        self.max_stdout_bytes = max_stdout_bytes
        self.max_stderr_bytes = max_stderr_bytes

    def __call__(self, inputs, timeout=None):
        request_id = None
        try:
            request = self.request_builder(inputs)
            if not isinstance(request, dict):
                raise ModelCallError("request_builder_invalid")
            request = dict(request)
            request["max_output_tokens"] = self.max_output_tokens
            # Counter must count the complete provider request, not only user text.
            input_upper = self.token_counter(request)
            if type(input_upper) is not int or input_upper < 0:
                raise ModelCallError("token_upper_bound_untrusted")
            if type(self.max_output_tokens) is not int or self.max_output_tokens <= 0:
                raise ModelCallError("max_output_tokens_invalid")
            if type(self.protocol_overhead_tokens) is not int or self.protocol_overhead_tokens < 0:
                raise ModelCallError("protocol_overhead_invalid")
            reserve_amount = input_upper + self.max_output_tokens + self.protocol_overhead_tokens
            reservation = self.ledger.reserve(self.day_key, reserve_amount)
            request_id = reservation.request_id

            result = self.runner(
                self.child_command, request,
                timeout=self.timeout if timeout is None else min(float(timeout), self.timeout),
                max_stdin_bytes=self.max_stdin_bytes,
                max_stdout_bytes=self.max_stdout_bytes,
                max_stderr_bytes=self.max_stderr_bytes)
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise ModelCallError("provider_call_failed")
            usage = result.get("usage")
            if not isinstance(usage, dict) or usage.get("complete") is not True:
                raise ModelCallError("usage_incomplete")
            input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
            if (type(input_tokens) is not int or input_tokens < 0
                    or type(output_tokens) is not int or output_tokens < 0):
                raise ModelCallError("usage_invalid")
            if output_tokens > self.max_output_tokens:
                raise ModelCallError("output_token_limit_exceeded")
            actual = input_tokens + output_tokens
            if not self.ledger.settle(request_id, actual):
                raise ModelCallError("budget_settlement_not_applied")
            actions = result.get("actions")
            if not isinstance(actions, list):
                raise ModelCallError("actions_invalid")
            return actions
        except Exception as exc:
            if request_id is not None:
                try:
                    self.ledger.mark_unknown(request_id)
                except Exception:
                    # Reserved amount remains charged; never refund on ledger failure.
                    pass
            if isinstance(exc, (BudgetError, ModelCallError, ChildTimeout)):
                raise
            raise ModelCallError("model_call_failed") from exc


def make_budgeted_model_caller(*, ledger_path, timezone_name, request_builder,
                               token_counter, child_command, daily_limit=50_000,
                               **kwargs):
    day_key = budget_day_key(timezone_name)
    ledger = BudgetLedger(ledger_path, daily_limit=daily_limit)
    if ledger.is_blocked(day_key):
        raise BudgetError("budget_day_blocked")
    return BudgetedModelCaller(
        ledger=ledger, day_key=day_key, request_builder=request_builder,
        token_counter=token_counter, child_command=child_command, **kwargs)


class EmotionRuntime:
    """可嵌入的隔离队列；没有 server.py/QQ bridge 自动挂接。"""
    def __init__(self, config: RuntimeConfig, task_processor: Callable,
                 logger: Optional[Callable] = None):
        self.config = config
        self.task_processor = task_processor
        self.logger = logger or (lambda event, reason=None: None)
        self.tasks = BoundedTaskQueue(config.queue_size)
        self._stop = threading.Event()
        self._drain_deadline = None
        self._threads = []
        self._start_lock = threading.Lock()

    def start(self):
        if not self.config.enabled:
            return False
        with self._start_lock:
            if self._stop.is_set():
                return False
            if self._threads:
                return True
            for index in range(max(1, self.config.workers)):
                thread = threading.Thread(target=self._worker,
                                          name="ophios-emotion-%d" % index, daemon=True)
                thread.start()
                self._threads.append(thread)
        return True

    def try_enqueue(self, task) -> bool:
        if not self.config.enabled:
            return False
        if not self._threads:
            self.start()
        # Serialize enqueue against close: once shutdown begins, no new work is accepted.
        with self._start_lock:
            if self._stop.is_set():
                return False
            try:
                accepted = self.tasks.put_nowait(task)
            except Exception:
                self.logger("enqueue_failed", "internal_error")
                return False
        if not accepted:
            self.logger("queue_dropped", "full_or_duplicate")
        return accepted

    def _worker(self):
        while True:
            if self._stop.is_set():
                deadline = self._drain_deadline
                if deadline is None or time.monotonic() >= deadline:
                    break
                if self.tasks.queue.empty():
                    break
            try:
                task = self.tasks.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                self.task_processor(task)
                self.logger("processed", None)
            except Exception:
                self.logger("task_failed", "worker_exception")
            finally:
                self.tasks.complete(task)

    def close(self):
        with self._start_lock:
            if not self._stop.is_set():
                self._drain_deadline = (
                    time.monotonic() + max(0.0, self.config.drain_timeout_sec)
                )
                self._stop.set()
            deadline = self._drain_deadline or time.monotonic()
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        # Any work still queued after the drain deadline is intentionally abandoned.


def process_task_with_phase2(task, *, db_path, model_caller_factory,
                             timeout=10.0, busy_timeout_ms=10_000):
    """真实调用冻结 update_emotions_sqlite；只允许传入隔离 DB 路径。"""
    if not isinstance(task, dict) or not isinstance(task.get("msg_key"), str):
        raise ValueError("invalid_emotion_task")
    phase2_dir = str(Path(__file__).resolve().parent)
    if phase2_dir not in sys.path:
        sys.path.insert(0, phase2_dir)
    import emotion_store
    caller = model_caller_factory(task)
    return emotion_store.update_emotions_sqlite(
        db_path, task["msg_key"], caller, timeout=timeout,
        busy_timeout_ms=busy_timeout_ms)
