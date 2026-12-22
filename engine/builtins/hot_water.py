"""
Purpose: One-off hot water runs.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..conditions import duration
from ..signals import SignalTable


class Refused(Exception):
    pass


def _iso(w: float) -> str:
    return datetime.fromtimestamp(w, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HotWater:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.max_s = duration(cfg.get("max", "20m"))
        self.soc_signal: str | None = cfg.get("soc")
        self.soc_floor = float(cfg.get("soc_floor", 0))
        self.current_signal: str | None = cfg.get("current")
        self.draw_above = float(cfg.get("draw_above", 5))
        self.idle_below = float(cfg.get("idle_below", 1))
        self.hot_after = duration(cfg.get("hot_after", "60s"))
        self.no_draw_after = duration(cfg.get("no_draw_after", "2m"))
        self.on = False
        self.since_wall = 0.0
        self.by = ""
        self.started = 0.0
        self.k4_on_s = 0.0
        self.drew = False
        self._idle_since: float | None = None
        self._last_tick: float | None = None
        self.amps: float | None = None
        self.last: dict | None = None
        self._last_wall = 0.0
        self.file: str | None = None
        self.events: list[tuple[str, dict]] = []

    def start(self, table: SignalTable, now: float, by: str = "") -> None:
        if self.on:
            return
        soc = self._read(table, self.soc_signal, now)
        if self.soc_floor > 0:
            if soc is None:
                raise Refused("house bank charge unknown - not starting the heater; use the kettle")
            if soc < self.soc_floor:
                raise Refused(f"house bank {soc:.0f} % - below the {self.soc_floor:.0f} % floor for the heater; "
                              f"use the kettle")
        self._begin(self.wall(), by, now, 0.0)
        bank = "unknown" if soc is None else f"{soc:.0f} %"
        self.events.append((f"hot water STARTED ({self.max_s / 60:g} min max, bank {bank}"
                            f"{', by ' + by if by else ''})", {"hot_water": True, "by": by, "soc": soc}))
        self._save()

    def stop(self, now: float, by: str = "", why: str = "tap", result: str = "stopped") -> None:
        if not self.on:
            return
        self.on = False
        self._last_wall = self.wall()
        self.last = {"why": why, "result": result, "at": _iso(self._last_wall), "by": by,
                     "minutes": round((now - self.started) / 60, 1)}
        self.events.append((f"hot water ended - {why}{', by ' + by if by else ''} "
                            f"({self.last['minutes']:g} min)", {"hot_water": False, "why": why, "result": result,
                                                                "by": by}))
        self._save()

    def _begin(self, since_wall: float, by: str, now: float, elapsed: float) -> None:
        self.on, self.since_wall, self.by = True, since_wall, by
        self.started = now - max(0.0, elapsed)
        self.k4_on_s, self.drew, self._idle_since, self._last_tick = 0.0, False, None, None

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"since": self.since_wall, "by": self.by} if self.on else {}))
        tmp.replace(p)

    def restore(self, now: float) -> bool:
        if not self.file:
            return False
        try:
            d = json.loads(Path(self.file).read_text())
        except (OSError, ValueError):
            return False
        if not isinstance(d, dict) or not d.get("since"):
            return False
        since = float(d["since"])
        if self.wall() - since >= self.max_s:
            return False
        self._begin(since, str(d.get("by", "")), now, self.wall() - since)
        return True

    @staticmethod
    def _read(table: SignalTable, name: str | None, now: float) -> float | None:
        if not name:
            return None
        r = table.read(name, now)
        try:
            return float(r.value) if r.known and r.value is not None else None
        except (TypeError, ValueError):
            return None

    def tick(self, table: SignalTable, now: float, k4_on: bool) -> bool:
        self.amps = self._read(table, self.current_signal, now)
        if not self.on:
            return False
        dt = 0.0 if self._last_tick is None else max(0.0, now - self._last_tick)
        self._last_tick = now
        if now - self.started >= self.max_s:
            self.stop(now, why=f"time limit {self.max_s / 60:g} min", result="time")
            return False
        if not k4_on:
            self._idle_since = None
            return True
        self.k4_on_s += dt
        a = self.amps
        if a is None:
            return True
        if a > self.draw_above:
            self.drew, self._idle_since = True, None
        elif a < self.idle_below:
            if self.drew:
                if self._idle_since is None:
                    self._idle_since = now
                if now - self._idle_since >= self.hot_after:
                    self.stop(now, why="tank hot (thermostat off)", result="hot")
                    return False
            elif self.k4_on_s >= self.no_draw_after:
                self.stop(now, why=f"no draw in {self.no_draw_after / 60:g} min - tank already hot, or the heater "
                                   f"breaker is off", result="no_draw")
                return False
        return True

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def view(self, now: float, k4_on: bool | None = None, soc: float | None = None) -> dict:
        if not self.on:
            state = "off"
        elif not k4_on:
            state = "held"
        elif self.amps is not None and self.amps > self.draw_above:
            state = "heating"
        else:
            state = "on_no_draw"
        return {"on": self.on, "state": state,
                "remaining_s": max(0, int(self.max_s - (now - self.started))) if self.on else 0,
                "since": _iso(self.since_wall) if self.on else None, "by": self.by if self.on else None,
                "amps": self.amps, "soc": soc, "soc_floor": self.soc_floor, "max_s": int(self.max_s),
                "last": None if self.last is None else {**self.last,
                                                        "age_s": max(0, int(self.wall() - self._last_wall))}}
