"""
Purpose: Signal table: latest value, staleness to UNKNOWN, simulation.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class _Unknown:

    _instance: "_Unknown | None" = None

    def __new__(cls) -> "_Unknown":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNKNOWN"

    def __bool__(self) -> bool:
        raise TypeError("UNKNOWN has no truth value - test for it explicitly")


UNKNOWN = _Unknown()

SILENT = "__silent__"


@dataclass(frozen=True)
class Reading:

    value: Any
    simulated: bool
    age: float | None

    @property
    def known(self) -> bool:
        return self.value is not UNKNOWN


@dataclass
class _Slot:
    max_age: float
    value: Any = UNKNOWN
    ts: float | None = None
    source: str = ""
    sim_value: Any = None
    sim_until: float | None = None
    sim_by: str = ""


@dataclass
class SignalTable:

    _slots: dict[str, _Slot] = field(default_factory=dict)

    def define(self, name: str, max_age: float) -> None:
        if max_age <= 0:
            raise ValueError(f"{name}: max_age must be > 0")
        self._slots[name] = _Slot(max_age=max_age)

    def names(self) -> list[str]:
        return sorted(self._slots)

    def _slot(self, name: str) -> _Slot:
        try:
            return self._slots[name]
        except KeyError:
            raise KeyError(f"undeclared signal: {name}") from None

    def update(self, name: str, value: Any, now: float, source: str = "") -> None:
        slot = self._slot(name)
        slot.value, slot.ts, slot.source = value, now, source

    def last_ts(self, name: str) -> float | None:
        return self._slot(name).ts

    def max_age(self, name: str) -> float:
        return self._slot(name).max_age

    def source(self, name: str) -> str:
        return self._slot(name).source

    def simulate(self, name: str, value: Any, now: float, duration: float, by: str = "") -> None:
        if duration <= 0:
            raise ValueError("simulation duration must be > 0")
        slot = self._slot(name)
        slot.sim_value, slot.sim_until, slot.sim_by = value, now + duration, by

    def end_simulation(self, name: str) -> None:
        slot = self._slot(name)
        slot.sim_value, slot.sim_until, slot.sim_by = None, None, ""

    def simulating(self, now: float) -> dict[str, dict]:
        out = {}
        for n, slot in self._slots.items():
            if slot.sim_until is None:
                continue
            if now >= slot.sim_until:
                self.end_simulation(n)
                continue
            out[n] = {"value": slot.sim_value, "left_s": round(slot.sim_until - now, 1), "by": slot.sim_by}
        return out

    def read(self, name: str, now: float) -> Reading:
        slot = self._slot(name)
        if slot.sim_until is not None:
            if now < slot.sim_until:
                if slot.sim_value == SILENT:
                    return Reading(UNKNOWN, simulated=True, age=None)
                return Reading(slot.sim_value, simulated=True, age=0.0)
            self.end_simulation(name)
        if slot.ts is None:
            return Reading(UNKNOWN, simulated=False, age=None)
        age = now - slot.ts
        if age > slot.max_age:
            return Reading(UNKNOWN, simulated=False, age=age)
        if slot.value is None:
            return Reading(UNKNOWN, simulated=False, age=age)
        return Reading(slot.value, simulated=False, age=age)

    def stale(self, now: float) -> list[str]:
        return [n for n in self.names() if not self.read(n, now).known]
