# -*- coding: utf-8 -*-
"""Phase 2 共用主聊天请求的情绪接入（无第二次模型调用）。

主聊天仍走 server.py 的 call_dify / brain_chat_tools / brain.build 现有 DeepSeek
链路。本模块只做三件事：
1) 请求前读取独立情绪库当前视图，把情绪状态与结构化输出要求追加到本轮 user 消息；
2) 请求后从同一次回复末尾拆出隐藏的情绪 JSON 区块，剥离后返回原聊天正文；
3) 用既有 BudgetLedger 结算情绪相关 Token，并把 actions 交给冻结的
   emotion.update_emotions + emotion_store 持久化。

默认 OPHIOS_EMOTION != 1 时完全关闭，不建库、不预扣、不修改消息。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import time

# server.py 以 phase2.emotion_shared_chat 作为包导入；冻结的 emotion_store.py 使用
# 顶层 `import emotion`，因此将本文件所在 phase2/ 目录加入 sys.path，避免包导入时
# 找不到冻结模块（不修改冻结文件本身）。
_PHASE2_DIR = os.path.dirname(os.path.abspath(__file__))
if _PHASE2_DIR not in sys.path:
    sys.path.insert(0, _PHASE2_DIR)

try:
    from .emotion_budget import BudgetError, BudgetLedger
    from .emotion_runtime import budget_day_key, make_msg_key
    from .emotion_server_integration import (
        DEFAULT_DAILY_TOKEN_LIMIT,
        _same_database,
        init_emotion_db,
    )
except ImportError:
    from emotion_budget import BudgetError, BudgetLedger
    from emotion_runtime import budget_day_key, make_msg_key
    from emotion_server_integration import (
        DEFAULT_DAILY_TOKEN_LIMIT,
        _same_database,
        init_emotion_db,
    )

import emotion
import emotion_store

EMOTION_BLOCK_START = "<<<OPHIOS_EMOTION_UPDATE>>>"
EMOTION_BLOCK_END = "<<<END_OPHIOS_EMOTION_UPDATE>>>"
PROTOCOL_OVERHEAD_TOKENS = 128
LAST_STATUS = {}


def _token_upper_bound_text(text):
    # DeepSeek 未暴露逐字段 usage；对“情绪相关增量文本”采用 UTF-8 字节上界 + 32，
    # 只多算不少算；最终与每日 50,000 硬上限一起由 BudgetLedger 原子约束。
    return len(str(text or "").encode("utf-8")) + 32


def _env_flag(env, key):
    return str(env.get(key, "0")).strip() == "1"


def _log(report, status, **fields):
    data = {"status": status}
    data.update(fields)
    try:
        LAST_STATUS.clear()
        LAST_STATUS.update(data)
    except Exception:
        pass
    if isinstance(report, dict):
        report.clear()
        report.update(data)
    try:
        _p = "/tmp/ophios_emotion_status.jsonl"
        with open(_p, "a", encoding="utf-8") as _f:
            _f.write(json.dumps(data, ensure_ascii=False, default=str) + "\n")
        os.chmod(_p, 0o644)
    except Exception:
        pass
    if status not in ("prepared", "applied", "disabled_by_flag", "skipped_tag",
                      "skipped_test", "skipped_message_id", "aborted"):
        try:
            logging.getLogger("ophios.emotion_shared").warning(
                "emotion shared request status=%s", status)
        except Exception:
            pass


def build_emotion_prompt(emotions):
    lines = [
        "【你此刻已有的情绪状态：只用于影响你这一轮说话的语气、措辞和态度，"
        "不要直接复述这段，也不要把 id 当作称呼】",
    ]
    if emotions:
        for e in emotions[: emotion.ACTIVE_MAX]:
            lines.append(
                "- id=%s kind=%s valence=%s intensity=%s confidence=%s status=%s cause=%s"
                % (e.get("id"), e.get("kind"), e.get("valence"), e.get("intensity"),
                   e.get("confidence"), e.get("status"), e.get("cause", ""))
            )
    else:
        lines.append("- 当前没有明显活跃情绪；如果这句话带来情绪变化，按下面格式新增。")
    lines.extend([
        "【同一请求的情绪更新输出要求（必须遵守，不是对对方说的话）】",
        "先正常生成你要给对方的回复，保持原有格式、[VOICE]、[pic:...] 等标记不变。",
        "回复写完后，无论有没有情绪变化，都必须在最后另起一行输出下面这个隐藏区块，不能漏掉：",
        EMOTION_BLOCK_START + '{"actions":[...]}' + EMOTION_BLOCK_END,
        "区块内只放一个 JSON 对象，不要解释、不要用代码块包裹；区块不属于给对方的正文。",
        "actions 数组里每个动作必须严格只有列出的字段，不能多也不能少：",
        '新增情绪：{"op":"add_new","kind":"1到32字情绪名","valence":-1到1小数,"confidence":0到1小数,"cause":"不超过200字的原因"}',
        '调整或清除已有情绪：{"op":"soften","target_id":"evt_0000"}（把 soften 换成 clear/strengthen/ref_tombstone 也一样，只允许 op 和 target_id 两个字段，绝对不要附带 confidence、cause 等字段）',
        '例：{"actions":[{"op":"soften","target_id":"evt_0000"}]}',
        "没有情绪变化就输出 {\"actions\":[]}；target_id 必须来自上面已存在的 id，不要编造。",
    ])
    return "\n".join(lines)


def _read_emotions_view(db_path):
    if not os.path.exists(db_path):
        return []
    # 预算账本与情绪库默认共用同一独立文件时，预算表可能先被创建而 state 表尚未建。
    con = sqlite3.connect(db_path, timeout=2.0)
    try:
        has_state = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state'"
        ).fetchone()
    finally:
        con.close()
    if not has_state:
        return []
    store = emotion_store.SQLiteEmotionStore(
        db_path, timeout=2.0, busy_timeout_ms=2000)
    try:
        snap = emotion.read_snapshot(int(time.time()), emotion.EMOTION_LOCK, store.get)
        if not snap.get("ok"):
            raise sqlite3.DatabaseError("emotion_state_corrupt")
        inputs = emotion.build_model_inputs(snap)
        return inputs.get("emotions", [])
    finally:
        store.close()


def prepare_chat(root, memory_db_path, *, raw_q=None, query=None, tag="main",
                 message_id=None, is_test=False, max_tokens=None, env=None, report=None):
    """请求前调用；返回上下文或 None。任何异常都不影响主聊天。"""
    try:
        env = os.environ if env is None else env
        if not _env_flag(env, "OPHIOS_EMOTION"):
            _log(report, "disabled_by_flag")
            return None
        if tag not in ("main", "call"):
            _log(report, "skipped_tag")
            return None
        if is_test:
            _log(report, "skipped_test")
            return None
        if type(message_id) is not int or message_id <= 0:
            _log(report, "skipped_message_id")
            return None
        # 必须拿到主聊天本次请求的真实输出上限：情绪区块与聊天正文共用同一
        # max_tokens，因此预留“整个输出上限”即可严格覆盖情绪区块输出 Token，
        # 保证结算永不超过预扣（不会在请求完成后才突破当日预算）。
        if type(max_tokens) is not int or max_tokens <= 0:
            _log(report, "invalid_max_tokens")
            return None
        root = os.path.abspath(root)
        memory_db_path = os.path.abspath(memory_db_path)
        db_path = os.path.abspath(
            env.get("OPHIOS_EMOTION_DB") or os.path.join(root, "ophios_emotion.db"))
        budget_db = os.path.abspath(env.get("OPHIOS_EMOTION_BUDGET_DB") or db_path)
        timezone_name = (env.get("OPHIOS_EMOTION_BUDGET_TZ") or "").strip()
        if not timezone_name:
            _log(report, "budget_timezone_not_configured")
            return None
        if _same_database(db_path, memory_db_path):
            _log(report, "emotion_db_not_isolated")
            return None
        if _same_database(budget_db, memory_db_path):
            _log(report, "budget_db_not_isolated")
            return None

        try:
            emotions = _read_emotions_view(db_path)
        except Exception:
            _log(report, "emotion_state_unavailable")
            return None
        prompt = build_emotion_prompt(emotions)
        input_upper = _token_upper_bound_text(prompt)
        reserve_amount = input_upper + max_tokens + PROTOCOL_OVERHEAD_TOKENS
        try:
            ledger = BudgetLedger(budget_db, daily_limit=DEFAULT_DAILY_TOKEN_LIMIT)
            day_key = budget_day_key(timezone_name)
            if ledger.is_blocked(day_key):
                _log(report, "budget_day_blocked")
                return None
            reservation = ledger.reserve(day_key, reserve_amount)
        except BudgetError as exc:
            _log(report, "budget_rejected", reason=str(exc)[:64])
            return None
        except Exception:
            _log(report, "budget_unavailable")
            return None
        _log(report, "prepared", reserved=reserve_amount)
        return {
            "db_path": db_path,
            "budget_db": budget_db,
            "day_key": day_key,
            "reservation_id": reservation.request_id,
            "message_id": message_id,
            "prompt": prompt,
            "input_upper": input_upper,
            "max_tokens": max_tokens,
            "reserved": reserve_amount,
        }
    except Exception:
        _log(report, "prepare_failed")
        return None


def inject_messages(messages, ctx):
    """把情绪状态与输出协议追加到本轮最后一条 user 消息，保持历史前缀缓存稳定。"""
    try:
        if not isinstance(ctx, dict) or not isinstance(messages, list) or not messages:
            return messages
        prompt = ctx.get("prompt")
        if not isinstance(prompt, str) or not prompt:
            return messages
        last = messages[-1]
        if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), str):
            last["content"] = last["content"] + "\n\n" + prompt
            _how = "appended_to_last_user"
        else:
            messages.append({"role": "user", "content": prompt})
            _how = "appended_new_user"
        try:
            with open("/tmp/ophios_emotion_raw_debug.json", "w", encoding="utf-8") as _f:
                json.dump({"inject": _how, "msgs": len(messages), "last_role": last.get("role") if isinstance(last, dict) else None,
                           "prompt_len": len(prompt), "last_len": len(messages[-1].get("content", ""))}, _f, ensure_ascii=False)
            os.chmod("/tmp/ophios_emotion_raw_debug.json", 0o644)
        except Exception:
            pass
        return messages
    except Exception:
        return messages


def split_response(raw):
    """返回 (可见回复, actions 或 None, 状态, 区块原文)。"""
    if not isinstance(raw, str):
        return raw, None, "invalid_response", ""
    start = raw.find(EMOTION_BLOCK_START)
    if start == -1:
        return raw, None, "emotion_block_missing", ""
    end = raw.find(EMOTION_BLOCK_END, start + len(EMOTION_BLOCK_START))
    if end == -1:
        cleaned = raw[:start].rstrip()
        return cleaned, None, "emotion_block_unterminated", ""
    block_text = raw[start + len(EMOTION_BLOCK_START):end].strip()
    cleaned = (raw[:start] + raw[end + len(EMOTION_BLOCK_END):]).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    parse_text = block_text
    if parse_text.startswith("```"):
        lines = parse_text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        parse_text = "\n".join(lines).strip()
    try:
        obj = json.loads(parse_text)
    except Exception:
        return cleaned, None, "emotion_block_invalid_json", block_text
    if isinstance(obj, dict) and isinstance(obj.get("actions"), list):
        actions = obj["actions"]
    elif isinstance(obj, list):
        actions = obj
    else:
        return cleaned, None, "emotion_block_invalid_schema", block_text
    return cleaned, actions, "ok", block_text


def _abort_reservation(ctx):
    if not isinstance(ctx, dict):
        return
    try:
        ledger = BudgetLedger(
            ctx["budget_db"], daily_limit=DEFAULT_DAILY_TOKEN_LIMIT)
        ledger.mark_unknown(ctx["reservation_id"])
    except Exception:
        pass


def finish_chat(root, memory_db_path, ctx, raw, *, report=None):
    """请求后调用；始终返回清理后的聊天正文，任何异常都不影响主聊天。"""
    try:
        if not isinstance(ctx, dict):
            return raw
        cleaned, actions, status, block_text = split_response(raw)
        try:
            with open("/tmp/ophios_emotion_raw_debug.json", "w", encoding="utf-8") as _f:
                json.dump({"status": status, "raw_len": len(raw) if isinstance(raw, str) else None,
                           "raw_tail": (raw[-400:] if isinstance(raw, str) else ""),
                           "block": block_text[:1200], "actions": actions}, _f, ensure_ascii=False, default=str)
            os.chmod("/tmp/ophios_emotion_raw_debug.json", 0o644)
        except Exception:
            pass
        if status != "ok":
            _abort_reservation(ctx)
            _log(report, status)
            # 已识别并剥离隐藏区块时必须返回干净正文；未识别时原样返回。
            return cleaned
        try:
            ledger = BudgetLedger(
                ctx["budget_db"], daily_limit=DEFAULT_DAILY_TOKEN_LIMIT)
            # 隐藏区块只是本次输出的一部分，其真实 Token 不可能超过主聊天
            # 本次 max_tokens；与字节上界取较小值仍是严格上界，且 <= 预扣额度。
            block_upper = min(
                _token_upper_bound_text(block_text),
                int(ctx["max_tokens"]),
            )
            actual = int(ctx["input_upper"]) + block_upper
            if actual > int(ctx["reserved"]):
                # 理论上不可达；若出现说明预扣口径被破坏，按 unknown 保持预扣并拒绝结算。
                raise BudgetError("budget_reservation_invariant_violated")
            settled = ledger.settle(ctx["reservation_id"], actual)
        except Exception:
            _abort_reservation(ctx)
            _log(report, "budget_settle_failed")
            return cleaned
        if not settled:
            _log(report, "budget_settle_not_applied")
            return cleaned
        if not isinstance(actions, list):
            _log(report, "actions_invalid")
            return cleaned
        try:
            init_emotion_db(ctx["db_path"])
            store = emotion_store.SQLiteEmotionStore(
                ctx["db_path"], timeout=2.0, busy_timeout_ms=2000)
            try:
                _valid, _rejected = emotion.sanitize_actions(actions)
                res = emotion.update_emotions(
                    make_msg_key(ctx["message_id"]),
                    lambda inputs, timeout=None: actions,
                    store=store,
                )
            finally:
                store.close()
            _log(report, "applied", result=(res or {}).get("status"),
                 actions=len(actions), valid=len(_valid),
                 rejected=[d.get("reason") for d in _rejected][:12],
                 ops=[a.get("op") for a in actions if isinstance(a, dict)][:12],
                 block_len=len(block_text), settled=actual)
        except Exception as _exc:
            _log(report, "apply_failed", settled=actual, exc=type(_exc).__name__,
                 msg=str(_exc)[:120])
        return cleaned
    except Exception:
        _abort_reservation(ctx)
        _log(report, "finish_failed")
        return raw


def abort_chat(root, memory_db_path, ctx, report=None):
    _abort_reservation(ctx)
    if isinstance(ctx, dict):
        _log(report, "aborted")
