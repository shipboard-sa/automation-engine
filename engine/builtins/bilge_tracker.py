"""
Purpose: Count bilge pump cycles and run time.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from ..signals import SignalTable
from .daily_log import SectionProvider

log = logging.getLogger("engine.bilge_tracker")

DEFAULT_PUMPS = {
    "salon": "io.salon_bilge_pump_running",
    "er":    "io.er_bilge_pump_running",
    "bow":   "io.bow_bilge_pump_running",
}


class _PumpState:
    __slots__ = ("label", "signal", "was_on", "on_since", "cycles", "runtime_s", "last_run_end")

    def __init__(self, label: str, signal: str):
        self.label = label
        self.signal = signal
        self.was_on: bool | None = None
        self.on_since: float | None = None
        self.cycles: int = 0
        self.runtime_s: float = 0.0
        self.last_run_end: float | None = None

    def reset_counters(self) -> None:
        self.cycles = 0
        self.runtime_s = 0.0


class BilgeTracker:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.dry_run: bool = cfg.get("dry_run", False)
        pump_cfg: dict = cfg.get("pumps", {})
        self._pumps: list[_PumpState] = []
        if pump_cfg:
            for label, signal in pump_cfg.items():
                self._pumps.append(_PumpState(label, signal))
        else:
            for label, signal in DEFAULT_PUMPS.items():
                self._pumps.append(_PumpState(label, signal))
        self.events: list[tuple[str, dict]] = []
        self._daily_reset_done: str | None = None

    def tick(self, table: SignalTable, now: float) -> None:
        for p in self._pumps:
            r = table.read(p.signal, now)
            if not r.known:
                p.was_on = None
                p.on_since = None
                continue
            on = bool(r.value)
            if on and not p.was_on:
                p.on_since = now
                p.cycles += 1
            elif not on and p.was_on and p.on_since is not None:
                duration = now - p.on_since
                p.runtime_s += duration
                p.last_run_end = now
                p.on_since = None
                self._emit_run(p, duration)
            elif on and p.on_since is not None:
                pass
            p.was_on = on

    def _emit_run(self, p: _PumpState, duration: float) -> None:
        text = (f"bilge_tracker: {p.label} pump ran {duration:.1f}s "
                f"(today: {p.cycles} cycles, {p.runtime_s:.0f}s total)")
        data = {"pump": p.label, "duration_s": round(duration, 1),
                "cycles_today": p.cycles, "runtime_today_s": round(p.runtime_s, 1)}
        if self.dry_run:
            log.info("bilge_tracker DRY RUN: %s", text)
        else:
            self.events.append((text, data))
        log.info(text)

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def daily_reset(self) -> None:
        for p in self._pumps:
            p.reset_counters()


    def name(self) -> str:
        return "bilge_tracker"

    def render(self, table: SignalTable, now: float, events_24h: list) -> str | None:
        lines = ["▸ Bilge pumps (24 h)"]
        any_activity = False
        for p in self._pumps:
            if p.cycles > 0 or p.runtime_s > 0:
                any_activity = True
                rt = p.runtime_s
                if rt >= 60:
                    rt_str = f"{rt / 60:.1f} min"
                else:
                    rt_str = f"{rt:.0f}s"
                lines.append(f"  {p.label}: {p.cycles} cycles, {rt_str}")
            else:
                lines.append(f"  {p.label}: —")
        self.daily_reset()
        if not any_activity:
            return "▸ Bilge pumps (24 h)\n  No activity"
        return "\n".join(lines)

    def view(self) -> dict:
        return {
            "pumps": {
                p.label: {
                    "cycles": p.cycles,
                    "runtime_s": round(p.runtime_s, 1),
                    "running": p.was_on is True and p.on_since is not None,
                }
                for p in self._pumps
            }
        }
