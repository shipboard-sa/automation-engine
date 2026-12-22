"""
Purpose: Solo watchkeeper 'I am up' timer.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..conditions import duration
from ..signals import SignalTable

UNDERWAY = ("MOTOR", "SAIL")


class Refused(Exception):
    pass


def _iso(w: float | None) -> str | None:
    return datetime.fromtimestamp(w, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if w else None


def solar_altitude(lat: float, lon: float, epoch: float) -> float:
    jd = epoch / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + 0.0003032 * t)) % 360
    m = math.radians(357.52911 + t * (35999.05029 - 0.0001537 * t))
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    c = (math.sin(m) * (1.914602 - t * (0.004817 + 0.000014 * t)) + math.sin(2 * m) * (0.019993 - 0.000101 * t)
         + math.sin(3 * m) * 0.000289)
    omega = math.radians(125.04 - 1934.136 * t)
    lam = math.radians(l0 + c - 0.00569 - 0.00478 * math.sin(omega))
    eps0 = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    eps = math.radians(eps0 + 0.00256 * math.cos(omega))
    decl = math.asin(math.sin(eps) * math.sin(lam))
    y = math.tan(eps / 2) ** 2
    l0r = math.radians(l0)
    eot = 4 * math.degrees(y * math.sin(2 * l0r) - 2 * e * math.sin(m) + 4 * e * y * math.sin(m) * math.cos(2 * l0r)
                           - 0.5 * y * y * math.sin(4 * l0r) - 1.25 * e * e * math.sin(2 * m))
    minutes = (epoch % 86400) / 60.0
    tst = (minutes + eot + 4 * lon) % 1440
    ha = math.radians(tst / 4 - 180)
    latr = math.radians(lat)
    cos_z = math.sin(latr) * math.sin(decl) + math.cos(latr) * math.cos(decl) * math.cos(ha)
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_z))))


def _fix(v) -> tuple[float, float] | None:
    if isinstance(v, dict) and isinstance(v.get("latitude"), (int, float)) and isinstance(v.get("longitude"),
                                                                                         (int, float)):
        return float(v["latitude"]), float(v["longitude"])
    return None


class Watchkeeper:
    def __init__(self, cfg: dict | None, crew_names: list[str] | None = None,
                 wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.position: str | None = cfg.get("position")
        self.modes = tuple(cfg.get("modes") or UNDERWAY)
        self.prompt_s = duration(cfg.get("prompt", "15m"))
        self.nudge_s = duration(cfg.get("nudge", "20m"))
        self.alarm_s = duration(cfg.get("alarm", "25m"))
        if not 0 < self.prompt_s < self.nudge_s < self.alarm_s:
            raise ValueError("watchkeeper: prompt < nudge < alarm, all > 0")
        self.sunset_alt = float(cfg.get("sunset_altitude", -0.833))
        self.enabled = cfg.get("enabled", True) is not False
        self.auto = cfg.get("auto", True) is not False
        self.on = False
        self.started_by = ""
        self.since: float | None = None
        self.up: float | None = None
        self.up_m: float | None = None
        self._tick_m: float = 0.0
        self.up_by = ""
        self.held = False
        self.fix: tuple[float, float] | None = None
        self.dark: bool | None = None
        self.stage = 0
        self.mode: str | None = None
        self.file: str | None = None
        self.events: list[tuple[str, dict]] = []
        self.crew_names: list[str] = list(crew_names or [])
        self.on_watch: str | None = None
        self._nudge_sent = False

    def start(self, mode: str | None, by: str = "", *, now: float) -> None:
        if not self.enabled:
            raise Refused("watch timer is switched off (engine.yml watchkeeper.enabled)")
        if mode not in self.modes:
            raise Refused(f"watch timer runs only underway ({' / '.join(self.modes)}) - mode is {mode or 'unknown'}")
        if self.on:
            return
        self._begin(by or "?", now)

    def end(self, by: str = "", why: str = "") -> None:
        if not self.on:
            return
        mins = round((self.wall() - (self.since or self.wall())) / 60)
        self.on, self.stage = False, 0
        self.held = bool(why == "" and self.mode in self.modes and self.dark)
        self.events.append((f"watch timer ENDED - {why or 'by ' + (by or '?')} ({mins} min)",
                            {"watch": False, "by": by, "why": why or "tap", "minutes": mins}))
        self._save()

    def im_up(self, by: str = "", *, now: float) -> None:
        if not self.on:
            raise Refused("no watch timer running")
        self._up(by or "?", now)

    def acked(self, by: str = "", *, now: float) -> bool:
        if self.on:
            self._up(f"ack {by or '?'}", now)
            return True
        return False

    def _up(self, by: str, now: float) -> None:
        was = self.stage
        was_nudge = self._nudge_sent
        self.up, self.up_m, self.up_by, self.stage, self._nudge_sent = self.wall(), now, by, 0, False
        if was_nudge:
            self.events.append((f"WF-602 watch check cleared (I'm up by {by})",
                                {"watch_nudge_clear": True}))
        if was:
            self.events.append((f"watch: I'm up ({by}) after stage {was}", {"watch_up": True, "by": by, "stage": was}))
        self._save()

    def set_on_watch(self, crew: str | None, by: str = "") -> None:
        if crew is not None and crew not in self.crew_names:
            raise Refused(f"unknown crew member {crew!r} - known: {', '.join(self.crew_names) or 'none'}")
        prev = self.on_watch
        self.on_watch = crew
        if crew != prev:
            label = crew or "all crew"
            self.events.append((f"watch roster: {label} on watch (by {by or '?'})",
                                {"on_watch": crew, "by": by}))
            self._save()

    def roster_view(self) -> dict:
        return {"on_watch": self.on_watch, "crew": list(self.crew_names)}

    def _nudge_targets(self) -> list[str]:
        if self.on_watch:
            return [self.on_watch]
        return list(self.crew_names) if self.crew_names else []

    def _begin(self, by: str, now: float) -> None:
        w = self.wall()
        self.on, self.started_by, self.since, self.up, self.up_by, self.stage, self.held = True, by, w, w, by, 0, False
        self.up_m = now
        self._nudge_sent = False
        self.events.append((f"watch timer STARTED ({'sunset, underway' if by == 'sunset' else 'by ' + by}) - "
                            f"check-in every {self.prompt_s / 60:g} min", {"watch": True, "by": by}))
        self._save()

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"on": self.on, "by": self.started_by, "since": self.since, "up": self.up,
                                   "up_by": self.up_by, "held": self.held,
                                   "on_watch": self.on_watch} if (self.on or self.held or self.on_watch) else {}))
        tmp.replace(p)

    def restore(self, now: float) -> bool:
        if not self.file:
            return False
        try:
            d = json.loads(Path(self.file).read_text())
        except (OSError, ValueError):
            return False
        if not isinstance(d, dict):
            return False
        self.held = bool(d.get("held"))
        ow = d.get("on_watch")
        if isinstance(ow, str) and ow in self.crew_names:
            self.on_watch = ow
        if not d.get("on") or not d.get("up"):
            return False
        if not self.enabled:
            self._save()
            return False
        self.on, self.started_by, self.since = True, str(d.get("by", "")), float(d.get("since") or d["up"])
        self.up, self.up_by = float(d["up"]), str(d.get("up_by", ""))
        self.up_m = now - max(0.0, self.wall() - self.up)
        return True

    def tick(self, table: SignalTable, mode: str | None, now: float) -> dict[str, bool]:
        self.mode = mode
        self._tick_m = now
        if self.position:
            r = table.read(self.position, now)
            f = _fix(r.value) if r.known else None
            if f:
                self.fix = f
        w = self.wall()
        self.dark = (solar_altitude(self.fix[0], self.fix[1], w) < self.sunset_alt) if self.fix else None
        underway = mode in self.modes
        if self.on and not underway and mode is not None:
            self.end(why=f"mode {mode}")
        if not underway or self.dark is False:
            if self.held:
                self.held = False
                self._save()
        if not self.on and self.enabled and self.auto and underway and self.dark and not self.held:
            self._begin("sunset", now)
        if self.on:
            el = now - (self.up_m if self.up_m is not None else now)
            prev_stage = self.stage
            self.stage = 3 if el >= self.alarm_s else 2 if el >= self.nudge_s else 1 if el >= self.prompt_s else 0
            if self.stage >= 2 and not self._nudge_sent:
                self._nudge_sent = True
                targets = self._nudge_targets()
                if targets:
                    mins = int(el / 60)
                    who_label = self.on_watch or "all crew"
                    self.events.append((
                        f"WF-602 watch check ({who_label}): {mins} min since last I'm up",
                        {"watch_nudge_phone": True, "notify": targets,
                         "severity": "NOTICE", "on_watch": self.on_watch}))
        else:
            self.stage = 0
        return {"watch.on": self.on, "watch.prompt": self.stage >= 1, "watch.nudge": self.stage >= 2,
                "watch.alarm": self.stage >= 3}

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def view(self, now: float | None = None) -> dict:
        m = self._tick_m if now is None else now
        el = max(0, int(m - self.up_m)) if self.on and self.up_m is not None else None
        return {"on": self.on, "stage": self.stage, "started_by": self.started_by if self.on else None,
                "since": _iso(self.since) if self.on else None, "last_up": _iso(self.up) if self.on else None,
                "last_up_by": self.up_by if self.on else None, "since_up_s": el,
                "next_prompt_s": max(0, int(self.prompt_s - el)) if el is not None else None,
                "prompt_s": int(self.prompt_s), "nudge_s": int(self.nudge_s), "alarm_s": int(self.alarm_s),
                "dark": self.dark, "held": self.held, "mode": self.mode,
                "on_watch": self.on_watch, "crew": list(self.crew_names)}
