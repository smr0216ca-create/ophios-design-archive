# -*- coding: utf-8 -*-
"""把 Phase 2 共用主聊天请求的情绪接入点应用到线上 server.py 的受控补丁脚本。

只读取输入文件并写出到新路径，绝不原地修改 /opt/ophios/server.py；
运行前校验输入 SHA-256 必须等于已审查的线上指纹。不修改原有记忆数据库，
不新增第二次模型请求，仅在同一次 brain_chat_tools 请求前注入情绪状态、
请求后剥离并保存结构化情绪结果。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import py_compile

EXPECTED_SHA256 = "fb4d6495b904fbd8ec77acd002e6903d8fbe2397dd5a80ed93bb249a67640dde"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def replace_once(text, old, new, label):
    count = text.count(old)
    if count != 1:
        raise RuntimeError("anchor %s matched %d times" % (label, count))
    return text.replace(old, new, 1)


def apply_patch(text):
    text = replace_once(
        text,
        'from urllib.parse import urlparse, parse_qs\n\n'
        'sys.stdout.reconfigure(encoding="utf-8", errors="replace")\n',
        'from urllib.parse import urlparse, parse_qs\n\n'
        '# --- Ophios Phase 2 emotion integration (shared request) ---\n'
        'os.environ.setdefault("OPHIOS_EMOTION", "1")\n'
        'os.environ.setdefault("OPHIOS_EMOTION_DB", "/opt/ophios/ophios_emotion.db")\n'
        'os.environ.setdefault("OPHIOS_EMOTION_BUDGET_DB", "/opt/ophios/ophios_emotion.db")\n'
        'os.environ.setdefault("OPHIOS_EMOTION_BUDGET_TZ", "Asia/Shanghai")\n'
        'try:\n'
        '    from phase2.emotion_shared_chat import (\n'
        '        prepare_chat as _emotion_prepare_chat,\n'
        '        inject_messages as _emotion_inject_messages,\n'
        '        finish_chat as _emotion_finish_chat,\n'
        '        abort_chat as _emotion_abort_chat,\n'
        '    )\n'
        'except Exception:\n'
        '    def _emotion_prepare_chat(*args, **kwargs):\n'
        '        return None\n\n'
        '    def _emotion_inject_messages(messages, ctx):\n'
        '        return messages\n\n'
        '    def _emotion_finish_chat(root, db_path, ctx, raw, **kwargs):\n'
        '        return raw\n\n'
        '    def _emotion_abort_chat(*args, **kwargs):\n'
        '        return None\n\n'
        'sys.stdout.reconfigure(encoding="utf-8", errors="replace")\n',
        "imports",
    )
    old = (
        '    _msgs = brain.build(hist, now_block(query), query, extra, sysex)\n'
        '    raw = brain_chat_tools(_msgs, tools=_toolset,\n'
        '                           max_tokens=mt, think=think, temperature=g["temp"], top_p=g["top_p"],\n'
        '                           frequency_penalty=g["freq"], presence_penalty=g["pres"], tag=tag)\n'
    )
    new = (
        '    _msgs = brain.build(hist, now_block(query), query, extra, sysex)\n'
        '    _emotion_ctx = None\n'
        '    try:\n'
        '        _emotion_ctx = _emotion_prepare_chat(\n'
        '            ROOT, DB_PATH, raw_q=raw_q, query=query,\n'
        '            tag=tag, message_id=cur_id, is_test=no_count,\n'
        '            max_tokens=mt)\n'
        '        if _emotion_ctx:\n'
        '            _emotion_inject_messages(_msgs, _emotion_ctx)\n'
        '        raw = brain_chat_tools(_msgs, tools=_toolset,\n'
        '                               max_tokens=mt, think=think, temperature=g["temp"], top_p=g["top_p"],\n'
        '                               frequency_penalty=g["freq"], presence_penalty=g["pres"], tag=tag)\n'
        '    except Exception:\n'
        '        _emotion_abort_chat(ROOT, DB_PATH, _emotion_ctx)\n'
        '        raise\n'
        '    if _emotion_ctx:\n'
        '        raw = _emotion_finish_chat(ROOT, DB_PATH, _emotion_ctx, raw)\n'
    )
    text = replace_once(text, old, new, "shared_request_hook")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--compile", action="store_true")
    args = parser.parse_args(argv)

    src = os.path.abspath(args.input)
    dst = os.path.abspath(args.output)
    if src == dst:
        raise SystemExit("refusing to overwrite input server.py in place")
    actual = sha256_file(src)
    if actual != EXPECTED_SHA256:
        raise SystemExit("server.py SHA-256 mismatch")
    with open(src, "r", encoding="utf-8") as fh:
        original = fh.read()
    patched = apply_patch(original)
    with open(dst, "w", encoding="utf-8", newline="") as fh:
        fh.write(patched)
    if args.compile:
        py_compile.compile(dst, doraise=True)
    print("patched output written:", dst)
    print("input_sha256:", actual)
    print("output_sha256:", sha256_file(dst))
    print("patched_lines:", len(patched.splitlines()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
