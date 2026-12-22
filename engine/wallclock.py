"""
Purpose: Wall-clock time source.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import time
from typing import Callable

_clock: Callable[[], float] = time.time


def now() -> float:
    return _clock()


def set(clock: Callable[[], float] | None) -> None:
    global _clock
    _clock = clock or time.time
