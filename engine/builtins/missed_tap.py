"""
Purpose: Correct the boat mode when the crew forgot to change it.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from ..conditions import duration
from ..signals import SignalTable
from .fence import distance_m

SECURED = ("DOCK", "ANCHOR")


class MissedTap:
    def __init__(self, cfg: dict | None, rpm: str | None, sog: str | None, motor_rpm: float = 0.0):
        cfg = cfg or {}
        self.enabled = bool(cfg) and bool(rpm) and bool(sog)
        self.dry_run = bool(cfg.get("dry_run", True))
        self.rpm, self.sog, self.motor_rpm = rpm, sog, motor_rpm
        self.sog_kn = float(cfg.get("sog", 1.0))
        self.hold = duration(cfg.get("for", "15s"))
        self.rearm = duration(cfg.get("rearm", "60s"))
        self.crew: list[str] = list(cfg.get("crew") or [])
        self.position: str | None = cfg.get("position")
        d = cfg.get("anchor_distance_m")
        self.anchor_distance: float | None = None if d is None else float(d)
        self.armed = True
        self.anchor_fix: dict | None = None
        self._since: float | None = None
        self._still: float | None = None
        self._said: str | None = None
        self._events: list[tuple[str, dict]] = []

    def motoring(self, table: SignalTable, now: float) -> tuple[bool | None, bool]:
        rpm, sog = table.read(self.rpm, now), table.read(self.sog, now)
        sim = rpm.simulated or sog.simulated
        if (sog.known and sog.value <= self.sog_kn) or (rpm.known and rpm.value <= self.motor_rpm):
            return False, sim
        if sog.known and rpm.known:
            return True, sim
        return None, sim

    def _fix(self, table: SignalTable, now: float) -> tuple[dict | None, bool]:
        if not self.position:
            return None, False
        r = table.read(self.position, now)
        v = r.value if r.known else None
        if isinstance(v, dict) and isinstance(v.get("latitude"), (int, float)) \
                and isinstance(v.get("longitude"), (int, float)):
            return {"latitude": v["latitude"], "longitude": v["longitude"]}, r.simulated
        return None, r.simulated

    def tapped(self, mode: str, table: SignalTable, now: float) -> None:
        self._since = self._still = self._said = None
        self.armed = self.motoring(table, now)[0] is not True
        self.anchor_fix = self._fix(table, now)[0] if mode == "ANCHOR" else None

    def _blocked(self, table: SignalTable, manual: str | None, now: float) -> tuple[str | None, bool]:
        if manual not in SECURED:
            return None, False
        reads = [table.read(s, now) for s in self.crew]
        aboard = [r for r in reads if r.known and r.value is True]
        if not aboard:
            return "no crew phone aboard (D-264)", False
        sim = all(r.simulated for r in aboard)
        if manual == "ANCHOR":
            if self.anchor_distance is None:
                return "the distance that counts as leaving the anchorage is not set (OQ-182)", sim
            fix, fix_sim = self._fix(table, now)
            if fix is None or self.anchor_fix is None:
                return "no position to compare with the anchorage", sim
            if distance_m(self.anchor_fix, fix) <= self.anchor_distance:
                return f"still within {self.anchor_distance:.0f} m of where ANCHOR was tapped", sim
            sim = sim or fix_sim
        return None, sim

    def tick(self, table: SignalTable, manual: str | None, now: float) -> bool:
        if not self.enabled:
            return False
        if manual != "ANCHOR":
            self.anchor_fix = None
        elif self.anchor_fix is None:
            self.anchor_fix = self._fix(table, now)[0]
        moving, sim = self.motoring(table, now)
        if moving is not True:
            self._since = None
            if moving is None:
                self._still = None
                return False
            if self._still is None:
                self._still = now
            if now - self._still >= self.rearm:
                self.armed, self._said = True, None
            return False
        self._still = None
        if manual == "MOTOR" or not self.armed:
            self._since = None
            return False
        if self._since is None:
            self._since = now
        if now - self._since < self.hold:
            return False
        was = manual or "no tap"
        why, allow_sim = self._blocked(table, manual, now)
        if why is not None:
            if why != self._said:
                self._said = why
                self._events.append((f"missed tap: engine running and moving, mode stays {was} - {why}",
                                     {"was": manual, "switched": False, "why": why}))
            return False
        self.armed, self._since = False, None
        said = f"engine running and over {self.sog_kn:g} kn for {self.hold:g} s, {was} -> MOTOR"
        if self.dry_run or sim or allow_sim:
            tag = "SIMULATED" if (sim or allow_sim) else "DRY RUN"
            self._events.append((f"missed tap {tag}, would switch: {said}", {"was": manual, "switched": False}))
            return False
        self._events.append((f"missed tap, switching: {said}", {"was": manual, "switched": True}))
        return True

    def drain(self) -> list[tuple[str, dict]]:
        out, self._events = self._events, []
        return out

    def view(self) -> dict:
        return {"enabled": self.enabled, "dry_run": self.dry_run, "armed": self.armed,
                "anchor_distance_m": self.anchor_distance}
