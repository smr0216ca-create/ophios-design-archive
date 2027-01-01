# -*- coding: utf-8 -*-
"""隔离测试用的主聊天成功收尾适配器；不导入、不修改 server.py。"""
from datetime import datetime, timezone

try:
    from .emotion_runtime import make_msg_key, should_ingest
except ImportError:
    from emotion_runtime import make_msg_key, should_ingest


def enqueue_after_successful_chat(runtime, context, response):
    """在调用方确认用户与 AI 消息均已落库后调用；始终原样返回主聊天响应。"""
    try:
        if not isinstance(context, dict):
            return response
        message_id = context.get("message_id")
        eligible = should_ingest(
            raw_source=context.get("raw_source"),
            is_call=context.get("is_call"),
            is_test=context.get("is_test"),
            test_on=context.get("test_on"),
            top_level=context.get("top_level"),
            success_path=(
                context.get("main_success") is True
                and context.get("user_message_saved") is True
                and context.get("assistant_message_saved") is True
            ),
            message_id=message_id,
            already_enqueued=context.get("already_enqueued", False),
        )
        if not eligible:
            return response
        current_message = context.get("current_message")
        if not isinstance(current_message, str) or not current_message:
            return response
        # Context is deliberately finite and structurally constrained.
        raw_context = context.get("finite_context", [])
        finite_context = []
        if isinstance(raw_context, (list, tuple)):
            for item in raw_context[-3:]:
                if not isinstance(item, dict):
                    continue
                role, content = item.get("role"), item.get("content")
                if role in ("user", "assistant") and isinstance(content, str):
                    finite_context.append({"role": role, "content": content[:2000]})
        task = {
            "msg_key": make_msg_key(message_id),
            "raw_source": context["raw_source"],
            "message_id": message_id,
            "current_message": current_message[:4000],
            "finite_context": finite_context,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        runtime.try_enqueue(task)
    except Exception:
        # Enqueue must never change the already completed main-chat response.
        pass
    return response
