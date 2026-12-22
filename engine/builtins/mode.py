"""
Purpose: Boat mode: DOCK / ANCHOR / MOTOR / SAIL / AWAY.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from ..signals import SignalTable

MODES = ("DOCK", "ANCHOR", "MOTOR", "SAIL", "AWAY")
SECURED = ("DOCK", "ANCHOR")


class BoatMode:

    def __init__(self, rpm: str | None, sog: str | None, anchor_armed: str | None = None,
                 motor_rpm: float = 0, motor_sog: float = 1.0, sail_sog: float = 1.5,
                 stationary_sog: float = 0.3):
        self.rpm, self.sog, self.anchor_armed = rpm, sog, anchor_armed
        self.motor_rpm, self.motor_sog, self.sail_sog = motor_rpm, motor_sog, sail_sog
        self.stationary_sog = stationary_sog
        self.manual: str | None = None
        self.basis: str | None = None
        self.inferred_last: str | None = None
        self.current: str | None = None

    def set_manual(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.manual, self.basis = mode, self.inferred_last

    def _val(self, table: SignalTable, name: str | None, now: float):
        if name is None:
            return None
        r = table.read(name, now)
        return r.value if r.known else None

    def infer(self, table: SignalTable, now: float) -> str | None:
        if self._val(table, self.anchor_armed, now) is True:
            return "ANCHOR"
        rpm, sog = self._val(table, self.rpm, now), self._val(table, self.sog, now)
        if sog is None or sog < self.stationary_sog or rpm is None:
            return None
        if rpm > self.motor_rpm and sog > self.motor_sog:
            return "MOTOR"
        if rpm <= self.motor_rpm and sog > self.sail_sog:
            return "SAIL"
        return None

    def tick(self, table: SignalTable, now: float) -> str | None:
        inferred = self.infer(table, now)
        if inferred is not None:
            self.inferred_last = inferred
        if self.manual in SECURED:
            pass
        elif self.manual is not None and inferred is not None:
            if self.basis is None:
                self.basis = inferred
            elif inferred != self.basis and inferred != self.manual:
                self.manual = self.basis = None
        if self.manual is not None:
            self.current = self.manual
        elif inferred is not None:
            self.current = inferred
        return self.current
