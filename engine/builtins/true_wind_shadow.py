"""
Purpose: Shadow true-wind computation, published only.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import math
from typing import Any

PREFIX = "automation.truewind_shadow."
MAX_KN = 80.0


def wind_vector(aws: float, awa_deg: float, vx: float, vy: float) -> tuple[float, float]:
    a = math.radians(awa_deg)
    tx = aws * math.sin(a) - vx
    ty = aws * math.cos(a) - vy
    spd = math.hypot(tx, ty)
    if spd < 1e-6:
        return 0.0, None
    return spd, math.degrees(math.atan2(tx, ty))


def _wrap180(d: float) -> float:
    return (d + 180.0) % 360.0 - 180.0


class TrueWindShadow:

    SIGNALS = {"aws": "sk.wind_app_kn", "awa": "sk.wind_app_deg", "stw": "sk.stw",
               "hdg": "sk.heading_msc", "sog": "sk.sog", "cog": "sk.cog"}

    def __init__(self, cfg: dict | None):
        cfg = cfg or {}
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.period: float = float(cfg.get("period", 1.0))
        self.stw_scale: float = float(cfg.get("stw_scale", 1.0))
        if not (0.5 <= self.stw_scale <= 2.0):
            raise ValueError(f"engine.yml true_wind_shadow.stw_scale {self.stw_scale}: outside 0.5..2.0 (a typo would skew every value)")
        self._last = -1e18
        self.values: dict[str, float] = {}

    def _inputs(self, table, now: float) -> dict[str, float | None]:
        out: dict[str, float | None] = {}
        for k, sig in self.SIGNALS.items():
            try:
                r = table.read(sig, now)
            except KeyError:
                out[k] = None
                continue
            v = r.value if r.known else None
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                v = None
            out[k] = None if v is None else float(v)
        for k in ("aws", "stw", "sog"):
            if out[k] is not None and not (0.0 <= out[k] <= MAX_KN):
                out[k] = None
        return out

    def tick(self, table, now: float) -> None:
        if not self.enabled or now - self._last < self.period:
            return
        self._last = now
        self.values = self.compute(self._inputs(table, now))

    def compute(self, i: dict[str, float | None]) -> dict[str, float]:
        v: dict[str, float] = {}
        aws, awa, stw, hdg, sog, cog = (i.get(k) for k in ("aws", "awa", "stw", "hdg", "sog", "cog"))
        if aws is None or awa is None:
            return v
        v["stw_scale"] = self.stw_scale
        if stw is not None:
            tws, twa = wind_vector(aws, awa, 0.0, stw * self.stw_scale)
            v["tws_kn"] = round(tws, 2)
            if twa is not None:
                v["twa_deg"] = round(twa, 1)
                if hdg is not None:
                    v["twd_deg"] = round((hdg + twa) % 360.0, 1)
        if sog is not None and cog is not None and hdg is not None:
            rel = math.radians(cog - hdg)
            gws, gwa = wind_vector(aws, awa, sog * math.sin(rel), sog * math.cos(rel))
            v["gws_kn"] = round(gws, 2)
            if gwa is not None:
                v["gwa_deg"] = round(gwa, 1)
                v["gwd_deg"] = round((hdg + gwa) % 360.0, 1)
        return v

    def published(self) -> dict[str, Any]:
        return {PREFIX + k: x for k, x in self.values.items()}

    def view(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "stw_scale": self.stw_scale, "values": dict(self.values)}
