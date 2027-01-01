# -*- coding: utf-8 -*-
"""安全占位 worker。未配置并审查供应商适配器前，始终 fail-closed。"""
import json
import sys

MAX_STDIN_BYTES = 128 * 1024


def main():
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        return 20
    try:
        request = json.loads(raw.decode("utf-8"))
    except Exception:
        return 21
    if not isinstance(request, dict):
        return 22
    # 不在此处猜测供应商、模型、凭据或数据政策。
    # 真实 provider adapter 必须另行审查/授权；当前隔离实现明确拒绝调用。
    sys.stdout.write(json.dumps({
        "ok": False,
        "error": "provider_not_configured"
    }, separators=(",", ":")))
    sys.stdout.flush()
    return 23


if __name__ == "__main__":
    raise SystemExit(main())
