"""
Purpose: Container healthcheck: ask the running engine whether it can still do its job.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request


def default_url(bind: str | None = None) -> str:
    bind = bind if bind is not None else os.environ.get("ENGINE_API_BIND", "")
    port = bind.rpartition(":")[2] if ":" in bind else (bind or "8200")
    return f"http://127.0.0.1:{port or 8200}/status"


def verdict(status: dict) -> tuple[bool, str]:
    lv = status.get("liveness")
    if not isinstance(lv, dict):
        return False, "unhealthy: /status has no liveness block (engine older than core v20?)"
    if lv.get("ok"):
        m = lv.get("modbus") or {}
        tail = f" - modbus {m.get('transport')} answering" if m else " - no Modbus bus"
        return True, "healthy" + tail
    return False, "unhealthy: " + "; ".join(lv.get("reasons") or ["liveness not ok"])


def check(url: str, timeout: float = 5.0) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return False, f"unhealthy: {url} not answering ({type(e).__name__}: {e})"
    return verdict(body)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="engine.healthcheck")
    ap.add_argument("--url", default=None)
    ap.add_argument("--timeout", type=float, default=5.0)
    a = ap.parse_args(argv)
    ok, line = check(a.url or default_url(), a.timeout)
    print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
