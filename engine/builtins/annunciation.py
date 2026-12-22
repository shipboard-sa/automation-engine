"""
Purpose: Horn and acknowledge handling.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..arbiter import Arbiter
from ..rules import Request

NAME = "annunciation"


@dataclass
class Alarm:
    rule: str
    severity: str
    message: str | None
    since: float
    simulated: bool


class Annunciator:
    def __init__(self, output: str, sound_on: list[str]):
        self.output = output
        self.sound_on = set(sound_on)
        self.active: dict[str, Alarm] = {}
        self.acked: set[str] = set()
        self.remembered: dict[str, str] = {}
        self.seq = 0
        self._requested = (False, False)

    def apply(self, executed: list[Request], now: float) -> None:
        for q in executed:
            if q.kind == "alarm":
                was = self.active.get(q.rule)
                self.active[q.rule] = Alarm(q.rule, q.payload["severity"], q.payload.get("message"),
                                            now, q.simulated)
                changed = (was is None or was.severity != q.payload["severity"]
                          or was.message != q.payload.get("message") or was.simulated != q.simulated)
                if changed:
                    self.seq += 1
                    self.acked.discard(q.rule)
                if (was is None and self.remembered.pop(q.rule, None) == q.payload["severity"] and not q.simulated
                        and q.payload["severity"] != "EMERGENCY"):
                    self.acked.add(q.rule)
            elif q.kind == "clear":
                if self.active.pop(q.rule, None) is not None:
                    self.seq += 1
                self.acked.discard(q.rule)

    def ack(self) -> list[str]:
        new = sorted(set(self.active) - self.acked)
        self.acked |= set(self.active)
        if new:
            self.seq += 1
        return new

    def sounding(self) -> list[Alarm]:
        return [a for k, a in self.active.items() if k not in self.acked and a.severity in self.sound_on]

    def tick(self, arbiter: Arbiter, now: float) -> bool | None:
        s = self.sounding()
        live = any(not a.simulated for a in s)
        sim_only = bool(s) and not live
        was_live, was_sim = self._requested
        self._requested = (live, sim_only)
        if sim_only and not was_sim:
            arbiter.builtin_set(NAME, self.output, True, now, simulated=True)
        if live == was_live:
            return None
        return live if arbiter.builtin_set(NAME, self.output, live, now) else None
