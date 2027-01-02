# -*- coding: utf-8 -*-
"""把 Phase 2 情绪接入点应用到当前线上 server.py 的受控补丁脚本。

只读取输入文件并写出到新路径，绝不原地修改 /opt/ophios/server.py；
运行前校验输入 SHA-256 必须等于已审查的线上指纹。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import py_compile
import sys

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
        '# --- Ophios Phase 2 emotion integration (default disabled) ---\n'
        'try:\n'
        '    from phase2.emotion_provider_adapter import (\n'
        '        get_production_provider_factory as _emotion_provider_factory,\n'
        '    )\n'
        '    from phase2.emotion_server_integration import (\n'
        '        server_chat_success as _emotion_server_chat_success,\n'
        '        close_server_integration as _emotion_server_close,\n'
        '    )\n'
        'except Exception:\n'
        '    def _emotion_provider_factory():\n'
        '        return None\n\n'
        '    def _emotion_server_chat_success(*args, **kwargs):\n'
        '        return kwargs.get("response")\n\n'
        '    def _emotion_server_close(*args, **kwargs):\n'
        '        return None\n\n'
        'sys.stdout.reconfigure(encoding="utf-8", errors="replace")\n',
        "imports",
    )
    text = replace_once(
        text,
        '        think_flag = bool(body.get("think"))\n'
        '        chat_src = str(body.get("source") or "web").strip().lower()\n',
        '        think_flag = bool(body.get("think"))\n'
        '        raw_chat_source = body.get("source")\n'
        '        if not isinstance(raw_chat_source, str):\n'
        '            raw_chat_source = ""\n'
        '        else:\n'
        '            raw_chat_source = raw_chat_source.strip()\n'
        '        chat_src = str(body.get("source") or "web").strip().lower()\n',
        "raw_source",
    )
    text = replace_once(
        text,
        '            if direct_hit:\n'
        '                if not is_test:\n'
        '                    if answer:\n'
        '                        save_msg("ai", answer)\n'
        '                    for p in pics_direct:\n'
        '                        save_msg("ai", "", image=p)\n'
        '                self._json({"answer": answer, "conversation_id": "",\n'
        '                            "image": img_path, "pics": pics_direct, "seen": ""})\n'
        '                return\n',
        '            if direct_hit:\n'
        '                direct_ai_saved = False\n'
        '                if not is_test:\n'
        '                    if answer:\n'
        '                        if save_msg("ai", answer):\n'
        '                            direct_ai_saved = True\n'
        '                    for p in pics_direct:\n'
        '                        if save_msg("ai", "", image=p):\n'
        '                            direct_ai_saved = True\n'
        '                if not is_test:\n'
        '                    try:\n'
        '                        _emotion_server_chat_success(\n'
        '                            ROOT, DB_PATH,\n'
        '                            provider_factory_getter=_emotion_provider_factory,\n'
        '                            raw_source=raw_chat_source,\n'
        '                            is_call=is_call,\n'
        '                            is_test=is_test,\n'
        '                            test_on=str(state_get("test_on", "0")),\n'
        '                            top_level=True,\n'
        '                            user_message_saved=(cur_id is not None),\n'
        '                            assistant_message_saved=direct_ai_saved,\n'
        '                            message_id=cur_id,\n'
        '                            current_message=query,\n'
        '                            finite_context=[],\n'
        '                            response=None,\n'
        '                        )\n'
        '                    except Exception:\n'
        '                        pass\n'
        '                self._json({"answer": answer, "conversation_id": "",\n'
        '                            "image": img_path, "pics": pics_direct, "seen": ""})\n'
        '                return\n',
        "direct_hit",
    )
    text = replace_once(
        text,
        '            if not is_test:\n'
        '                for line in [x.strip() for x in answer.split("\\n") if x.strip()]:\n'
        '                    save_msg("ai", line, source=chat_src)\n'
        '                for p in pics:\n'
        '                    save_msg("ai", "", image=p, source=chat_src)\n\n'
        '            if not is_test:\n'
        '                maybe_extract()\n',
        '            normal_ai_saved = False\n'
        '            if not is_test:\n'
        '                for line in [x.strip() for x in answer.split("\\n") if x.strip()]:\n'
        '                    if save_msg("ai", line, source=chat_src):\n'
        '                        normal_ai_saved = True\n'
        '                for p in pics:\n'
        '                    if save_msg("ai", "", image=p, source=chat_src):\n'
        '                        normal_ai_saved = True\n\n'
        '            if not is_test:\n'
        '                try:\n'
        '                    _emotion_server_chat_success(\n'
        '                        ROOT, DB_PATH,\n'
        '                        provider_factory_getter=_emotion_provider_factory,\n'
        '                        raw_source=raw_chat_source,\n'
        '                        is_call=is_call,\n'
        '                        is_test=is_test,\n'
        '                        test_on=str(state_get("test_on", "0")),\n'
        '                        top_level=True,\n'
        '                        user_message_saved=(cur_id is not None),\n'
        '                        assistant_message_saved=normal_ai_saved,\n'
        '                        message_id=cur_id,\n'
        '                        current_message=query,\n'
        '                        finite_context=[],\n'
        '                        response=None,\n'
        '                    )\n'
        '                except Exception:\n'
        '                    pass\n\n'
        '            if not is_test:\n'
        '                maybe_extract()\n',
        "normal_success",
    )
    text = replace_once(
        text,
        '    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()\n',
        '    try:\n'
        '        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()\n'
        '    finally:\n'
        '        try:\n'
        '            _emotion_server_close(ROOT, DB_PATH)\n'
        '        except Exception:\n'
        '            pass\n',
        "serve_forever_shutdown",
    )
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
