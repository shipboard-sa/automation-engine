"""
Purpose: Tank filling sessions.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..conditions import duration
from ..signals import SignalTable

TANKS = ("water_port", "water_stbd", "fuel_port", "fuel_stbd")
SAMPLE_EVERY = 5.0
WM_REFUSED = ("the watermaker is filling this tank - it stops itself at 95 %; "
              "stop the watermaker to end it")


class WatermakerFilling(Exception):
    def __init__(self, tank: str):
        super().__init__(WM_REFUSED)
        self.tank = tank


class _Session:
    def __init__(self, source: str, since_wall: float, by: str, now: float, start_floor: float | None):
        self.source, self.since_wall, self.by = source, since_wall, by
        self.started = now
        self.start_floor = start_floor
        self.best = start_floor
        self.start_ceiling: float | None = None
        self.last_rise = now
        self.active = source == "tap"

    def as_json(self) -> dict:
        return {"source": self.source, "since": self.since_wall, "by": self.by}


class FillSessions:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.floor_s = duration(cfg.get("floor", "3m"))
        self.confirm_rise = float(cfg.get("confirm_rise", 2))
        self.idle_end = duration(cfg.get("idle_end", "20m"))
        self.max_s = duration(cfg.get("max", "4h"))
        tanks = cfg.get("tanks") or {}
        self.tanks: dict[str, dict] = {k: dict(tanks[k]) for k in TANKS if k in tanks}
        wm = cfg.get("watermaker") or {}
        self.wm_signal: str | None = wm.get("signal")
        self.wm_above = float(wm.get("running_above", 50))
        self.wm_off_after = duration(wm.get("off_after", "60s"))
        self.wm_tanks = [t for t in (wm.get("tanks") or []) if t in self.tanks]
        self.wm_running = False
        self.wm_watts: float | None = None
        self._wm_low_since: float | None = None
        self.samples: dict[str, deque[tuple[float, float]]] = {k: deque() for k in self.tanks}
        self.sessions: dict[str, _Session] = {}
        self.file: str | None = None
        self.events: list[tuple[str, dict]] = []

    def level(self, tank: str, table: SignalTable, now: float) -> float | None:
        r = table.read(self.tanks[tank]["signal"], now)
        return float(r.value) if r.known and r.value is not None else None

    def floor(self, tank: str, now: float) -> float | None:
        xs = [v for t, v in self.samples.get(tank, ()) if now - t <= self.floor_s]
        return min(xs) if xs else None

    def start(self, tank: str, now: float, by: str = "", source: str = "tap") -> None:
        if tank not in self.tanks:
            raise KeyError(tank)
        s = self.sessions.get(tank)
        if s and s.source == "watermaker" and source == "tap":
            raise WatermakerFilling(tank)
        if s and s.source == "tap" and source == "tap":
            return
        f = self.floor(tank, now)
        self.sessions[tank] = _Session(source, self.wall(), by, now, f)
        self.events.append((f"fill {tank} STARTED ({source}{', by ' + by if by else ''})",
                            {"tank": tank, "fill": True, "source": source, "by": by}))
        self._save()

    def stop(self, tank: str, now: float, by: str = "", why: str = "tap") -> None:
        if tank not in self.tanks:
            raise KeyError(tank)
        s = self.sessions.get(tank)
        if why == "tap" and s and s.source == "watermaker":
            raise WatermakerFilling(tank)
        if self.sessions.pop(tank, None) is not None:
            self.events.append((f"fill {tank} ended ({why}{', by ' + by if by else ''})",
                                {"tank": tank, "fill": False, "why": why, "by": by}))
            self._save()

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: s.as_json() for k, s in self.sessions.items() if s.source == "tap"}))
        tmp.replace(p)

    def restore(self, now: float) -> list[str]:
        if not self.file:
            return []
        try:
            d = json.loads(Path(self.file).read_text())
        except (OSError, ValueError):
            return []
        out = []
        for tank, s in (d or {}).items():
            if tank in self.tanks and isinstance(s, dict):
                ss = _Session("tap", float(s.get("since") or self.wall()), str(s.get("by", "")), now, None)
                if self.wall() - ss.since_wall > self.max_s:
                    continue
                self.sessions[tank] = ss
                out.append(tank)
        return out

    def tick(self, table: SignalTable, now: float) -> dict[str, bool]:
        for tank in self.tanks:
            v = self.level(tank, table, now)
            q = self.samples[tank]
            if v is not None and (not q or now - q[-1][0] >= SAMPLE_EVERY):
                q.append((now, v))
            while q and now - q[0][0] > max(self.floor_s, 60.0) * 2:
                q.popleft()
        self._watermaker(table, now)
        for tank, s in list(self.sessions.items()):
            q = self.samples.get(tank)
            if q and now - s.started <= self.floor_s:
                v = q[-1][1]
                s.start_ceiling = v if s.start_ceiling is None else max(s.start_ceiling, v)
            f = self.floor(tank, now)
            if f is not None and s.start_floor is None:
                s.start_floor = s.best = f
            if f is not None and s.best is not None and f > s.best:
                s.best, s.last_rise = f, now
            if (not s.active and f is not None and s.start_ceiling is not None and now - s.started > self.floor_s
                    and f - s.start_ceiling >= self.confirm_rise):
                s.active = True
                self.events.append((f"fill {tank}: the watermaker is filling this string ({s.start_ceiling:.0f} -> "
                                    f"{f:.0f} %)", {"tank": tank, "target": True}))
            if s.source == "tap":
                if now - s.started > self.max_s:
                    self.stop(tank, now, why=f"time limit {self.max_s / 3600:g} h")
                elif now - s.last_rise > self.idle_end:
                    self.stop(tank, now, why=f"no rise for {self.idle_end / 60:g} min")
        return {t: bool(self.sessions.get(t) and self.sessions[t].active) for t in TANKS}

    def _watermaker(self, table: SignalTable, now: float) -> None:
        if not self.wm_signal:
            return
        r = table.read(self.wm_signal, now)
        self.wm_watts = float(r.value) if r.known and r.value is not None else None
        on = self.wm_watts is not None and self.wm_watts > self.wm_above
        if on:
            self._wm_low_since = None
            if not self.wm_running:
                self.wm_running = True
                for t in self.wm_tanks:
                    if t not in self.sessions:
                        self.start(t, now, source="watermaker")
        elif self.wm_running:
            if self._wm_low_since is None:
                self._wm_low_since = now
            if now - self._wm_low_since >= self.wm_off_after:
                self.wm_running = False
                for t, s in list(self.sessions.items()):
                    if s.source == "watermaker":
                        self.stop(t, now, why="watermaker stopped")

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def view(self, table: SignalTable | None = None, now: float | None = None) -> dict:
        def iso(w: float) -> str:
            return datetime.fromtimestamp(w, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out = {"tanks": {}, "watermaker": {"running": self.wm_running, "watts": self.wm_watts}}
        for t, c in self.tanks.items():
            s = self.sessions.get(t)
            lvl = self.level(t, table, now) if table is not None and now is not None else None
            out["tanks"][t] = {"label": c.get("label", t), "level": lvl,
                               "session": None if not s else {"source": s.source, "since": iso(s.since_wall),
                                                              "by": s.by, "active": s.active}}
        return out
