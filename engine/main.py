"""
Purpose: The 4 Hz loop around Engine.tick(), and the JSON-lines audit log.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from . import wallclock
from .core import Engine, Event, TickOut

log = logging.getLogger("engine")
OVERRUN_LIMIT = 4


def _utc_day(epoch: float) -> date:
    return datetime.fromtimestamp(epoch, timezone.utc).date()


class JsonlLog:

    def __init__(self, path: str | Path):
        self.path = Path(path)
        today = _utc_day(wallclock.now())
        try:
            st = self.path.stat()
            self.day = _utc_day(st.st_mtime) if st.st_size else today
        except FileNotFoundError:
            self.day = today
        self.f = self._open()

    def __call__(self, kind: str, obj) -> None:
        rec = asdict(obj) if hasattr(obj, "__dataclass_fields__") else dict(obj)
        today = _utc_day(wallclock.now())
        if today > self.day:
            self._rotate(today)
        elif self.f.closed:
            self.f = self._open()
        self.f.write(json.dumps({"kind": kind, **rec}, default=str) + "\n")
        self.f.flush()

    def _open(self):
        return open(self.path, "a", encoding="utf-8")

    def _rotate(self, today: date) -> None:
        done, self.day = self.day, today
        self.f.close()
        try:
            n, target = 0, self.path.with_name(f"{self.path.stem}-{done.isoformat()}{self.path.suffix}")
            while target.exists() or target.with_name(target.name + ".gz").exists():
                n += 1
                target = self.path.with_name(f"{self.path.stem}-{done.isoformat()}.{n}{self.path.suffix}")
            os.rename(self.path, target)
            log.info("audit log: %s -> %s", self.path.name, target.name)
        except OSError as e:
            log.warning("audit log: could not rotate %s (%s) - still writing to it", self.path, e)
        finally:
            self.f = self._open()


def log_sink(writes: dict[str, bool]) -> None:
    for fn, on in writes.items():
        log.info("RELAY %s -> %s (no adapter yet: not written)", fn, "ON" if on else "OFF")


async def run(engine: Engine, sink: Callable[[dict[str, bool]], None] = log_sink,
              stop: asyncio.Event | None = None, wake: asyncio.Event | None = None,
              clock: Callable[[], float] = time.monotonic, period: float = 0.25,
              record: Callable[[str, object], None] | None = None,
              max_ticks: int | None = None,
              on_event: Callable[[Event], object] | None = None) -> int:
    stop = stop or asyncio.Event()
    wake = wake or asyncio.Event()
    if record:
        engine.arbiter.sink = lambda d: record("audit", d)
    overruns = ticks = 0
    while not stop.is_set() and (max_ticks is None or ticks < max_ticks):
        t0 = clock()
        out: TickOut = engine.tick(t0)
        ticks += 1
        if out.writes:
            sink(out.writes)
        for ev in out.events:
            log.info("%s %s%s", ev.source, "[SIM] " if ev.simulated else "", ev.what)
            if record:
                record("event", ev)
            if on_event:
                try:
                    on_event(ev)
                except Exception:
                    log.exception("event hook failed for %s", ev.what)
        spent = clock() - t0
        overruns = overruns + 1 if spent > period else 0
        engine.loop_ok = overruns < OVERRUN_LIMIT
        wake.clear()
        try:
            await asyncio.wait_for(wake.wait(), timeout=max(0.0, period - spent))
        except asyncio.TimeoutError:
            pass
    return ticks
