"""
Purpose: Evening battery projection.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..signals import SignalTable

SIGNALS = ("bedtime_energy.fire", "bedtime_energy.projected_soc", "bedtime_energy.hours_needed")


class BedbedtimeEnergy:
    def __init__(self, cfg: dict | None, wall=None):
        cfg = cfg or {}
        self.check_hour: int = cfg.get("check_hour", 16)
        self.bedtime_hour: int = cfg.get("bedtime_hour", 21)
        self.soc_floor: float = cfg.get("soc_floor", 30)
        self.bank_ah: float = cfg.get("bank_ah", 800)
        self.charge_rate_ah: float = cfg.get("charge_rate_ah", 80)
        self.soc_signal: str = cfg.get("soc", "sk.house_soc")
        self.current_signal: str = cfg.get("current", "sk.house_current")
        self.shore_signal: str = cfg.get("shore", "sk.shore_available")
        self.tz = ZoneInfo(cfg.get("tz", "UTC"))
        self.wall = wall

    def tick(self, table: SignalTable, now: float) -> dict[str, object]:
        out: dict[str, object] = {}
        w = self.wall() if self.wall else now
        local = datetime.fromtimestamp(w, tz=self.tz)
        local_hour = local.hour

        if local_hour != self.check_hour:
            out["bedtime_energy.fire"] = False
            return out

        shore = table.read(self.shore_signal, now)
        if shore.known and shore.value:
            out["bedtime_energy.fire"] = False
            return out

        soc = table.read(self.soc_signal, now)
        current = table.read(self.current_signal, now)
        if not soc.known or not current.known:
            out["bedtime_energy.fire"] = False
            return out

        if current.value >= 0:
            out["bedtime_energy.fire"] = False
            return out

        hours_to_bed = (self.bedtime_hour - local_hour) - local.minute / 60.0
        if hours_to_bed <= 0:
            out["bedtime_energy.fire"] = False
            return out

        discharge_a = abs(current.value)
        discharge_ah = discharge_a * hours_to_bed
        soc_drop = (discharge_ah / self.bank_ah) * 100.0
        projected_soc = soc.value - soc_drop

        if projected_soc >= self.soc_floor:
            out["bedtime_energy.fire"] = False
            return out

        deficit_pct = self.soc_floor - projected_soc
        deficit_ah = deficit_pct * self.bank_ah / 100.0
        hours_needed = deficit_ah / self.charge_rate_ah

        out["bedtime_energy.fire"] = True
        out["bedtime_energy.projected_soc"] = round(projected_soc, 1)
        out["bedtime_energy.hours_needed"] = round(hours_needed, 1)
        return out
