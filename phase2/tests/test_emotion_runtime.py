# -*- coding: utf-8 -*-
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PHASE2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PHASE2))

from emotion_budget import BudgetError, BudgetLedger
from emotion_runtime import (
    BudgetedModelCaller, BoundedTaskQueue, ChildTimeout, ModelCallError,
    run_child, should_ingest,
)


def _reserve_in_process(db_path, results):
    ledger = BudgetLedger(db_path, daily_limit=100)
    try:
        ledger.reserve("2027-01-02", 30)
        results.put(True)
    except BudgetError:
        results.put(False)


def _settle_in_process(db_path, request_id, results):
    ledger = BudgetLedger(db_path, daily_limit=100)
    try:
        results.put(ledger.settle(request_id, 20))
    except Exception as exc:
        results.put("error:%s" % exc)


def test_budget_reserve_is_atomic_under_concurrency(tmp_path):
    path = str(tmp_path / "budget.db")
    ledgers = [BudgetLedger(path, daily_limit=100) for _ in range(8)]
    accepted = []
    lock = threading.Lock()

    def reserve(i):
        try:
            result = ledgers[i].reserve("2027-01-02", 30)
            with lock:
                accepted.append(result)
        except BudgetError:
            pass

    threads = [threading.Thread(target=reserve, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(accepted) == 3
    assert ledgers[0].used_tokens("2027-01-02") == 90


def test_budget_settlement_is_idempotent_and_cross_day(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "budget.db"), daily_limit=100)
    reservation = ledger.reserve("2027-01-02", 80)
    assert ledger.used_tokens("2027-01-02") == 80
    assert ledger.settle(reservation.request_id, 25) is True
    assert ledger.settle(reservation.request_id, 25) is False
    assert ledger.used_tokens("2027-01-02") == 25
    assert ledger.used_tokens("2027-01-03") == 0
    # Late settlement remains attached to the original request day.
    next_day = ledger.reserve("2027-01-03", 70)
    assert ledger.used_tokens("2027-01-03") == 70
    assert ledger.mark_unknown(next_day.request_id) is True
    assert ledger.used_tokens("2027-01-03") == 70


def test_unknown_keeps_full_reservation_and_overrun_blocks_day(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "budget.db"), daily_limit=100)
    unknown = ledger.reserve("2027-01-02", 40)
    assert ledger.mark_unknown(unknown.request_id)
    assert ledger.used_tokens("2027-01-02") == 40
    overrun = ledger.reserve("2027-01-03", 20)
    assert ledger.settle(overrun.request_id, 21)
    assert ledger.is_blocked("2027-01-03")
    with pytest.raises(BudgetError):
        ledger.reserve("2027-01-03", 1)


def test_strict_source_allowlist_and_filters():
    base = dict(is_call=False, is_test=False, test_on="0", top_level=True,
                success_path=True, message_id=7)
    assert should_ingest(raw_source="web", **base)
    assert should_ingest(raw_source="qq", **base)
    for source in (None, "", "WEB", " web", "web ", "sky", 1, {}):
        assert not should_ingest(raw_source=source, **base)
    assert not should_ingest(raw_source="web", **{**base, "is_call": True})
    assert not should_ingest(raw_source="web", **{**base, "test_on": "1"})
    assert not should_ingest(raw_source="web", **{**base, "message_id": 0})


def test_queue_is_bounded_and_pending_deduplicates():
    tasks = BoundedTaskQueue(maxsize=1)
    first = {"msg_key": "msg_1"}
    assert tasks.put_nowait(first)
    assert not tasks.put_nowait({"msg_key": "msg_1"})
    assert not tasks.put_nowait({"msg_key": "msg_2"})
    assert tasks.dropped_full == 1
    taken = tasks.get()
    tasks.complete(taken)
    assert tasks.put_nowait({"msg_key": "msg_1"})


def test_budgeted_wrapper_precharges_before_runner_and_settles_before_return(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "budget.db"), daily_limit=1000)
    events = []

    def request_builder(inputs):
        events.append(("build", inputs))
        return {"messages": [{"role": "user", "content": str(inputs)}]}

    def counter(request):
        return 100

    def runner(command, request, **kwargs):
        assert ledger.used_tokens("2027-01-02") == 210
        events.append(("runner", request))
        return {"ok": True, "actions": [],
                "usage": {"complete": True, "input_tokens": 20, "output_tokens": 5}}

    caller = BudgetedModelCaller(
        ledger=ledger, day_key="2027-01-02", request_builder=request_builder,
        token_counter=counter, child_command=["unused"], max_output_tokens=100,
        protocol_overhead_tokens=10, runner=runner)
    actual_inputs = {"emotions": [], "tombstones": []}
    assert caller(actual_inputs) == []
    assert events[0] == ("build", actual_inputs)
    assert events[1][0] == "runner"
    assert ledger.used_tokens("2027-01-02") == 25


def test_budget_failure_never_starts_runner(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "budget.db"), daily_limit=10)
    started = []
    caller = BudgetedModelCaller(
        ledger=ledger, day_key="2027-01-02", request_builder=lambda x: {"x": x},
        token_counter=lambda x: 100, child_command=["unused"],
        max_output_tokens=100, protocol_overhead_tokens=10,
        runner=lambda *a, **k: started.append(True))
    with pytest.raises(BudgetError):
        caller({"emotions": [], "tombstones": []})
    assert started == []


def test_child_reads_and_returns_protocol_json():
    script = (
        "import sys,json; sys.stdin.read(); "
        "print(json.dumps({'ok':True,'actions':[],'usage':"
        "{'complete':True,'input_tokens':1,'output_tokens':1}}))"
    )
    result = run_child([sys.executable, "-c", script], {"x": 1}, timeout=2)
    assert result["ok"] is True
    assert result["usage"]["output_tokens"] == 1


def test_child_timeout_is_enforced():
    with pytest.raises(ChildTimeout):
        run_child([sys.executable, "-c", "import time; time.sleep(5)"],
                  {"x": 1}, timeout=0.1)


def test_real_phase2_sqlite_entry_receives_real_inputs_and_closes(tmp_path):
    import emotion_store

    db_path = str(tmp_path / "emotion.db")
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE state(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    con.execute("INSERT INTO state(k,v) VALUES('emotions','[]')")
    con.execute("INSERT INTO state(k,v) VALUES('emotion_tombstones','[]')")
    con.execute("INSERT INTO state(k,v) VALUES('emotion_seq','0')")
    con.commit()
    con.close()

    ledger = BudgetLedger(str(tmp_path / "budget.db"), daily_limit=1000)
    seen = []
    runner_events = []

    def request_builder(inputs):
        seen.append(inputs)
        return {"messages": [{"role": "system", "content": "test"},
                             {"role": "user", "content": json.dumps(inputs)}]}

    def runner(command, request, **kwargs):
        runner_events.append(ledger.used_tokens("2027-01-02"))
        return {"ok": True, "actions": [],
                "usage": {"complete": True, "input_tokens": 12, "output_tokens": 3}}

    def caller_factory():
        return BudgetedModelCaller(
            ledger=ledger, day_key="2027-01-02", request_builder=request_builder,
            token_counter=lambda req: 100, child_command=["unused"],
            max_output_tokens=100, protocol_overhead_tokens=10, runner=runner)

    caller = caller_factory()
    result = emotion_store.update_emotions_sqlite(db_path, "msg_123", caller)
    assert seen == [{"emotions": [], "tombstones": []}]
    assert runner_events == [210]
    assert ledger.used_tokens("2027-01-02") == 15
    assert isinstance(result, dict) and "status" in result
    # A second connection can immediately acquire a write transaction after return.
    verify = sqlite3.connect(db_path, isolation_level=None)
    verify.execute("BEGIN IMMEDIATE")
    verify.execute("ROLLBACK")
    verify.close()

def test_child_stderr_limit_is_enforced_without_logging_content():
    script = "import sys,time; sys.stderr.write('x'*8192); sys.stderr.flush(); time.sleep(2)"
    with pytest.raises(ModelCallError, match="child_output_limit_exceeded"):
        run_child([sys.executable, "-c", script], {"x": 1},
                  timeout=1, max_stderr_bytes=1024)


def test_child_stdout_limit_is_enforced():
    script = "print('x'*8192)"
    with pytest.raises(ModelCallError, match="child_output_limit_exceeded"):
        run_child([sys.executable, "-c", script], {"x": 1},
                  timeout=1, max_stdout_bytes=1024)


def test_chat_adapter_enqueues_only_after_both_messages_persist_and_preserves_response():
    from emotion_chat_adapter import enqueue_after_successful_chat

    class Runtime:
        def __init__(self):
            self.tasks = []
        def try_enqueue(self, task):
            self.tasks.append(task)
            return True

    runtime = Runtime()
    response = {"status": 200, "answer": "unchanged"}
    context = {
        "raw_source": "web", "is_call": False, "is_test": False, "test_on": "0",
        "top_level": True, "main_success": True, "user_message_saved": True,
        "assistant_message_saved": True, "message_id": 42,
        "current_message": "hello",
        "finite_context": [{"role": "user", "content": "earlier"}],
    }
    returned = enqueue_after_successful_chat(runtime, context, response)
    assert returned is response
    assert len(runtime.tasks) == 1
    assert runtime.tasks[0]["msg_key"] == "msg_42"
    assert runtime.tasks[0]["finite_context"] == [
        {"role": "user", "content": "earlier"}]

    runtime.tasks.clear()
    context["assistant_message_saved"] = False
    assert enqueue_after_successful_chat(runtime, context, response) is response
    assert runtime.tasks == []


def test_budget_ledger_is_shared_across_processes(tmp_path):
    import multiprocessing

    path = str(tmp_path / "shared-budget.db")
    BudgetLedger(path, daily_limit=100)

    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    workers = [ctx.Process(target=_reserve_in_process, args=(path, results))
               for _ in range(6)]
    for process in workers:
        process.start()
    for process in workers:
        process.join(10)
        assert process.exitcode == 0
    outcomes = [results.get(timeout=2) for _ in workers]
    assert sum(outcomes) == 3
    assert BudgetLedger(path, daily_limit=100).used_tokens("2027-01-02") == 90


def test_reserved_budget_survives_ledger_reopen(tmp_path):
    path = str(tmp_path / "persistent.db")
    first = BudgetLedger(path, daily_limit=100)
    reservation = first.reserve("2027-01-02", 55)
    reopened = BudgetLedger(path, daily_limit=100)
    assert reopened.used_tokens("2027-01-02") == 55
    with pytest.raises(BudgetError):
        reopened.reserve("2027-01-02", 50)
    assert reservation.request_id


def test_concurrent_duplicate_settlement_refunds_only_once(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "settle.db"), daily_limit=100)
    reservation = ledger.reserve("2027-01-02", 80)
    outcomes = []
    lock = threading.Lock()

    def settle():
        value = ledger.settle(reservation.request_id, 20)
        with lock:
            outcomes.append(value)

    threads = [threading.Thread(target=settle) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == [False, True]
    assert ledger.used_tokens("2027-01-02") == 20


def test_disabled_runtime_never_starts_worker_or_enqueues():
    from emotion_runtime import EmotionRuntime, RuntimeConfig

    runtime = EmotionRuntime(RuntimeConfig(enabled=False), lambda task: None)
    assert runtime.try_enqueue({"msg_key": "msg_1"}) is False
    assert runtime._threads == []
    runtime.close()


def test_chat_adapter_swallows_enqueue_failure_and_preserves_main_response():
    from emotion_chat_adapter import enqueue_after_successful_chat

    class BrokenRuntime:
        def try_enqueue(self, task):
            raise RuntimeError("must_not_escape")

    response = {"status": 200, "answer": "still returned"}
    context = {
        "raw_source": "qq", "is_call": False, "is_test": False, "test_on": "0",
        "top_level": True, "main_success": True, "user_message_saved": True,
        "assistant_message_saved": True, "message_id": 8, "current_message": "hi",
    }
    assert enqueue_after_successful_chat(BrokenRuntime(), context, response) is response


def test_child_simultaneous_pipe_pressure_is_bounded():
    script = (
        "import os,time\n"
        "for i in range(200):\n"
        " os.write(1,b'x'*4096); os.write(2,b'y'*4096)"
    )
    with pytest.raises(ModelCallError, match="child_output_limit_exceeded"):
        run_child([sys.executable, "-c", script], {"x": 1},
                  timeout=2, max_stdout_bytes=8192, max_stderr_bytes=8192)


def test_child_timeout_keeps_reservation_charged(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "timeout.db"), daily_limit=1000)

    def timeout_runner(*args, **kwargs):
        raise ChildTimeout("simulated_timeout")

    caller = BudgetedModelCaller(
        ledger=ledger, day_key="2027-01-02", request_builder=lambda x: {"x": x},
        token_counter=lambda x: 10, child_command=["unused"],
        max_output_tokens=20, protocol_overhead_tokens=5, runner=timeout_runner)
    with pytest.raises(ChildTimeout):
        caller({"emotions": [], "tombstones": []})
    assert ledger.used_tokens("2027-01-02") == 35


def test_local_http_provider_end_to_end_without_vendor_sdk(tmp_path):
    """预算预扣→隔离子进程→本地 HTTP mock→usage 结算，全程不接真实供应商。"""
    import http.server
    import json
    import threading

    handled = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            assert payload["max_output_tokens"] == 32
            body = json.dumps({
                "ok": True, "actions": [{"type": "noop"}],
                "usage": {"complete": True, "input_tokens": 7, "output_tokens": 3},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            handled.set()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:%d/" % server.server_port
        script = (
            "import sys,json,urllib.request\n"
            "r=json.loads(sys.stdin.buffer.read())\n"
            "q=urllib.request.Request(" + repr(url) + ","
            "data=json.dumps(r).encode(),headers={'Content-Type':'application/json'},method='POST')\n"
            "with urllib.request.urlopen(q) as x: print(x.read().decode())\n"
        )
        ledger = BudgetLedger(str(tmp_path / "e2e-budget.db"), daily_limit=500)
        caller = BudgetedModelCaller(
            ledger=ledger, day_key="2027-01-02",
            request_builder=lambda inputs: {"messages": [{"role": "user", "content": inputs["text"]}]},
            token_counter=lambda request: 20,
            child_command=[sys.executable, "-c", script],
            max_output_tokens=32, protocol_overhead_tokens=8,
            timeout=3, runner=run_child,
        )
        actions = caller({"text": "local test"})
        assert actions == [{"type": "noop"}]
        assert handled.is_set()
        # 20 + 32 + 8 reserved, then reconciled to actual 7 + 3.
        assert ledger.used_tokens("2027-01-02") == 10
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_http_request_blocked_forever_is_killed_by_parent_timeout():
    """真实 HTTP socket read 阻塞；父进程必须终止发起请求的子进程。"""
    import http.server

    release = threading.Event()
    entered = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            release.wait(10)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"late")
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d/" % server.server_port
    script = (
        "import urllib.request\n"
        "urllib.request.urlopen(" + repr(url) + ")"
    )
    spawned = []

    def capturing_popen(*args, **kwargs):
        proc = subprocess.Popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    started = time.monotonic()
    try:
        with pytest.raises(ChildTimeout, match="hard_timeout"):
            run_child([sys.executable, "-c", script], {"request": "blocked"},
                      timeout=0.35, popen_factory=capturing_popen)
        elapsed = time.monotonic() - started
        assert entered.is_set(), "child never reached the blocking HTTP handler"
        assert elapsed >= 0.30, "child exited before hard timeout instead of blocking on HTTP"
        assert elapsed < 3
        assert len(spawned) == 1
        assert spawned[0].poll() is not None, "child process was not reaped"
        assert spawned[0].returncode not in (None, 0), "child was not terminated by parent"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_child_crash_after_reservation_keeps_budget_unknown(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "crash.db"), daily_limit=500)
    caller = BudgetedModelCaller(
        ledger=ledger, day_key="2027-01-02",
        request_builder=lambda x: {"x": x},
        token_counter=lambda x: 10,
        child_command=[sys.executable, "-c", "raise SystemExit(9)"],
        max_output_tokens=20, protocol_overhead_tokens=5,
        timeout=2, runner=run_child,
    )
    with pytest.raises(ModelCallError, match="child_nonzero_exit"):
        caller({"text": "crash"})
    # Unknown usage never refunds the full reservation.
    assert ledger.used_tokens("2027-01-02") == 35


def test_worker_recovers_after_task_exception_and_releases_dedupe():
    from emotion_runtime import EmotionRuntime, RuntimeConfig

    completed = []
    failures = []

    def processor(task):
        if task["msg_key"] == "msg_bad":
            raise RuntimeError("synthetic worker crash")
        completed.append(task["msg_key"])

    runtime = EmotionRuntime(
        RuntimeConfig(enabled=True, queue_size=4, workers=1, drain_timeout_sec=1),
        processor,
        logger=lambda event, reason=None: failures.append((event, reason)),
    )
    try:
        assert runtime.try_enqueue({"msg_key": "msg_bad"})
        assert runtime.try_enqueue({"msg_key": "msg_good"})
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if "msg_good" in completed:
                break
            time.sleep(0.02)
        assert completed == ["msg_good"]
        assert ("task_failed", "worker_exception") in failures
        assert runtime.try_enqueue({"msg_key": "msg_bad"})
    finally:
        runtime.close()


def test_runtime_close_drains_queued_tasks_until_deadline_and_rejects_new_work():
    from emotion_runtime import EmotionRuntime, RuntimeConfig

    first_started = threading.Event()
    release_first = threading.Event()
    completed = []

    def processor(task):
        if task["msg_key"] == "msg_first":
            first_started.set()
            assert release_first.wait(2)
        completed.append(task["msg_key"])

    runtime = EmotionRuntime(
        RuntimeConfig(enabled=True, queue_size=4, workers=1, drain_timeout_sec=1.5),
        processor,
    )
    assert runtime.try_enqueue({"msg_key": "msg_first"})
    assert first_started.wait(2)
    assert runtime.try_enqueue({"msg_key": "msg_second"})

    closer = threading.Thread(target=runtime.close)
    closer.start()
    try:
        deadline = time.monotonic() + 1
        while not runtime._stop.is_set() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert runtime._stop.is_set()
        assert runtime.try_enqueue({"msg_key": "msg_after_close"}) is False
        release_first.set()
        closer.join(timeout=2)
        assert not closer.is_alive()
        assert completed == ["msg_first", "msg_second"]
        assert all(not worker.is_alive() for worker in runtime._threads)
    finally:
        release_first.set()
        closer.join(timeout=2)


def test_budget_late_settlement_keeps_original_day_and_does_not_touch_new_day(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "cross-day.db"), daily_limit=100)
    old = ledger.reserve("2027-01-02", 60)
    new = ledger.reserve("2027-01-03", 70)
    # Usage for the old request arrives after the day has rolled over.
    assert ledger.settle(old.request_id, 15) is True
    assert ledger.used_tokens("2027-01-02") == 15
    assert ledger.used_tokens("2027-01-03") == 70
    assert ledger.used_tokens("2027-01-04") == 0
    assert ledger.settle(new.request_id, 20) is True
    assert ledger.used_tokens("2027-01-03") == 20


def test_budget_settlement_write_failure_preserves_reservation(tmp_path):
    path = str(tmp_path / "settle-fail.db")
    ledger = BudgetLedger(path, daily_limit=100)
    reservation = ledger.reserve("2027-01-02", 60)
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TRIGGER reject_settled BEFORE UPDATE ON budget_requests "
            "WHEN NEW.state='settled' BEGIN SELECT RAISE(ABORT,'forced_settle_failure'); END"
        )
        con.commit()
    finally:
        con.close()
    with pytest.raises(sqlite3.DatabaseError):
        ledger.settle(reservation.request_id, 20)
    # Failed settlement must not release or shrink the reservation.
    assert ledger.used_tokens("2027-01-02") == 60
    con = sqlite3.connect(path)
    try:
        con.execute("DROP TRIGGER reject_settled")
        con.commit()
    finally:
        con.close()
    assert ledger.settle(reservation.request_id, 20) is True
    assert ledger.used_tokens("2027-01-02") == 20


def test_budget_duplicate_request_id_reserve_fails_closed(tmp_path, monkeypatch):
    import emotion_budget

    path = str(tmp_path / "duplicate-id.db")
    ledger = BudgetLedger(path, daily_limit=100)

    class FixedUUID:
        hex = "duplicate_request_id"

    monkeypatch.setattr(emotion_budget.uuid, "uuid4", lambda: FixedUUID())
    first = ledger.reserve("2027-01-02", 30)
    assert first.request_id == "duplicate_request_id"
    with pytest.raises(BudgetError, match="request_id_conflict"):
        ledger.reserve("2027-01-02", 30)
    assert ledger.used_tokens("2027-01-02") == 30


def test_budget_duplicate_settle_and_unknown_only_one_transition_wins(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "race.db"), daily_limit=100)
    reservation = ledger.reserve("2027-01-02", 50)
    barrier = threading.Barrier(3)
    outcomes = []
    lock = threading.Lock()

    def run(fn):
        barrier.wait()
        value = fn()
        with lock:
            outcomes.append(value)

    t1 = threading.Thread(target=run, args=(lambda: ledger.settle(reservation.request_id, 10),))
    t2 = threading.Thread(target=run, args=(lambda: ledger.mark_unknown(reservation.request_id),))
    t1.start()
    t2.start()
    barrier.wait()
    t1.join(2)
    t2.join(2)
    assert sorted(outcomes) == [False, True]
    # Winner decides usage; either way there is exactly one terminal transition.
    assert ledger.used_tokens("2027-01-02") in (10, 50)
    assert ledger.settle(reservation.request_id, 1) is False
    assert ledger.mark_unknown(reservation.request_id) is False


def test_runtime_close_before_start_rejects_start_and_enqueue():
    from emotion_runtime import EmotionRuntime, RuntimeConfig

    runtime = EmotionRuntime(RuntimeConfig(enabled=True, queue_size=4), lambda task: None)
    runtime.close()
    assert runtime.start() is False
    assert runtime._threads == []
    assert runtime.try_enqueue({"msg_key": "msg_after_close"}) is False


def test_runtime_close_timeout_abandons_queued_tasks_and_returns():
    from emotion_runtime import EmotionRuntime, RuntimeConfig

    first_started = threading.Event()
    release_first = threading.Event()
    completed = []

    def processor(task):
        if task["msg_key"] == "msg_first":
            first_started.set()
            assert release_first.wait(3)
        completed.append(task["msg_key"])

    runtime = EmotionRuntime(
        RuntimeConfig(enabled=True, queue_size=4, workers=1, drain_timeout_sec=0.2),
        processor,
    )
    assert runtime.try_enqueue({"msg_key": "msg_first"})
    assert first_started.wait(2)
    assert runtime.try_enqueue({"msg_key": "msg_second"})
    assert runtime.try_enqueue({"msg_key": "msg_third"})
    started = time.monotonic()
    runtime.close()
    elapsed = time.monotonic() - started
    assert elapsed >= 0.15
    assert elapsed < 1.0, "close must return after drain deadline even if a task is slow"
    assert runtime.try_enqueue({"msg_key": "msg_late"}) is False
    assert completed == []
    release_first.set()
    runtime._threads[0].join(timeout=2)
    assert not runtime._threads[0].is_alive()
    # In-flight task was allowed to finish; tasks still queued at deadline were abandoned.
    assert completed == ["msg_first"]


def test_budget_duplicate_settlement_across_processes_is_idempotent(tmp_path):
    import multiprocessing

    path = str(tmp_path / "cross-process-settle.db")
    ledger = BudgetLedger(path, daily_limit=100)
    reservation = ledger.reserve("2027-01-02", 80)
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    workers = [ctx.Process(target=_settle_in_process,
                           args=(path, reservation.request_id, results))
               for _ in range(2)]
    for process in workers:
        process.start()
    for process in workers:
        process.join(10)
        assert process.exitcode == 0
    outcomes = [results.get(timeout=2) for _ in workers]
    assert sorted(outcomes) == [False, True]
    assert BudgetLedger(path, daily_limit=100).used_tokens("2027-01-02") == 20


def test_budget_operations_do_not_leak_file_descriptors(tmp_path):
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("requires /proc/self/fd")
    ledger = BudgetLedger(str(tmp_path / "fd.db"), daily_limit=1000)
    before = len(os.listdir("/proc/self/fd"))
    for i in range(25):
        reservation = ledger.reserve("2027-01-02", 30)
        assert ledger.settle(reservation.request_id, 10) is True
        assert ledger.used_tokens("2027-01-02") >= 10
    after = len(os.listdir("/proc/self/fd"))
    assert after <= before + 2, "budget ledger leaked connections/file descriptors"


def test_t074_isolated_real_requests_client_hard_timeout_60s():
    """T74 隔离版：真实 requests 客户端连接真实本地阻塞 HTTP 服务，默认 60 秒硬超时。"""
    import http.server

    release = threading.Event()
    entered = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            release.wait(120)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"late")
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d/" % server.server_port
    script = (
        "import requests\n"
        "requests.get(" + repr(url) + ", timeout=300)\n"
    )
    spawned = []

    def capturing_popen(*args, **kwargs):
        proc = subprocess.Popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    started = time.monotonic()
    try:
        with pytest.raises(ChildTimeout, match="hard_timeout"):
            run_child([sys.executable, "-c", script], {"request": "t74-blocked"},
                      timeout=60.0, popen_factory=capturing_popen)
        elapsed = time.monotonic() - started
        assert entered.is_set(), "real requests client never reached blocking HTTP server"
        assert elapsed >= 59.5, "hard timeout fired too early"
        assert elapsed < 75.0, "hard timeout took too long"
        assert len(spawned) == 1
        assert spawned[0].poll() is not None, "child process was not reaped"
        assert spawned[0].returncode not in (None, 0), "child process was not terminated"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
