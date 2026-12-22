"""
Purpose: Position fence around the berth.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import math

from ..signals import SignalTable

EARTH_M = 6371008.8


def distance_m(a: dict, b: dict) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * EARTH_M * math.asin(min(1.0, math.sqrt(h)))


def _fix(v) -> dict | None:
    if isinstance(v, dict) and isinstance(v.get("latitude"), (int, float)) and isinstance(v.get("longitude"), (int, float)):
        return v
    return None


class SlipFence:
    def __init__(self, position: str | None):
        self.position = position
        self.centre: dict | None = None

    def tick(self, mode: str | None, table: SignalTable, now: float) -> None:
        if mode != "DOCK" or self.position is None:
            self.centre = None
            table.update("fence.armed", False, now, "engine")
            return
        r = table.read(self.position, now)
        fix = _fix(r.value) if r.known else None
        if self.centre is None and fix is not None:
            self.centre = {"latitude": fix["latitude"], "longitude": fix["longitude"]}
        table.update("fence.armed", self.centre is not None, now, "engine")
        if self.centre is not None and fix is not None:
            table.update("fence.distance", distance_m(self.centre, fix), now, "engine")
