"""
Purpose: Heartbeat output so the alarm panel knows the computer is alive.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from ..arbiter import Arbiter
from ..signals import SignalTable

NAME = "heartbeat"


class Heartbeat:
    def __init__(self, output: str | None, period: float, pulse: float, requires: list[str],
                 startup_grace_s: float = 0):
        if not 0 < pulse < period:
            raise ValueError("heartbeat: need 0 < pulse < period")
        self.output, self.period, self.pulse, self.requires = output, period, pulse, list(requires)
        self.startup_grace_s = startup_grace_s
        self._t0: float | None = None
        self.last_start: float | None = None
        self.state = False
        self.healthy = False
        self.reasons: list[str] = ["not started"]

    def check(self, table: SignalTable, now: float, ready: bool, loop_ok: bool) -> tuple[bool, list[str]]:
        reasons = []
        in_grace = self._t0 is not None and (now - self._t0) < self.startup_grace_s
        if not ready and not in_grace:
            reasons.append("engine not ready")
        if not loop_ok:
            reasons.append("loop overrunning")
        reasons += [f"{s} stale" for s in self.requires if not table.read(s, now).known]
        return not reasons, reasons

    def tick(self, arbiter: Arbiter, table: SignalTable, now: float, ready: bool,
             loop_ok: bool) -> tuple[bool | None, str | None]:
        if self._t0 is None:
            self._t0 = now
        ok, reasons = self.check(table, now, ready, loop_ok)
        event = None
        if ok != self.healthy:
            event = "healthy - heartbeat pulsing" if ok else "UNHEALTHY - heartbeat stopped: " + ", ".join(reasons)
            if not ok:
                self.last_start = None
        self.healthy, self.reasons = ok, reasons
        if self.output is None:
            return None, event
        want = False
        if ok:
            if self.last_start is None or now - self.last_start >= self.period:
                self.last_start = now
            want = now - self.last_start < self.pulse
        if want == self.state:
            return None, event
        if arbiter.builtin_set(NAME, self.output, want, now, quiet=True):
            self.state = want
            return want, event
        return None, event
