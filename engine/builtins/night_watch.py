"""
Purpose: Night watch arm / disarm.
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
from zoneinfo import ZoneInfo

from ..conditions import duration
from ..signals import SignalTable


def _minutes(hhmm: str) -> int:
    h, _, m = hhmm.strip().partition(":")
    v = int(h) * 60 + int(m or 0)
    if not 0 <= v < 24 * 60:
        raise ValueError(f"time {hhmm!r} must be HH:MM")
    return v


def parse_window(spec: str) -> tuple[int, int]:
    a, sep, b = str(spec).partition("-")
    if not sep:
        raise ValueError(f"window {spec!r} must be HH:MM-HH:MM")
    return _minutes(a), _minutes(b)


def in_window(minute: int, window: tuple[int, int]) -> bool:
    start, end = window
    return start <= minute < end if start <= end else (minute >= start or minute < end)


class NightWatch:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.window = parse_window(cfg.get("window", "22:00-06:00"))
        self.tz = ZoneInfo(cfg.get("tz", "UTC"))
        self.nudge_after = duration(cfg.get("nudge_after", "5m"))
        self.cockpit: str | None = cfg.get("cockpit")
        self.wall = wall
        self.armed = False
        self.since: float | None = None
        self.by = ""
        self.file: str | None = None
        self._quiet_from: float | None = None
        self.nudge = False
        self.night = False

    def set(self, armed: bool, now: float, by: str = "") -> None:
        self.armed, self.since, self.by = bool(armed), self.wall(), by
        self._quiet_from = None if self.armed else now
        self.nudge = False
        self._save()

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"armed": self.armed, "since": self.since, "by": self.by}))
        tmp.replace(p)

    def restore(self, now: float) -> bool | None:
        if not self.file:
            return None
        try:
            d = json.loads(Path(self.file).read_text())
            self.armed, self.since, self.by = bool(d["armed"]), d.get("since"), str(d.get("by", ""))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self._quiet_from = None if self.armed else now
        return self.armed

    def tick(self, table: SignalTable, now: float) -> bool:
        local = datetime.fromtimestamp(self.wall(), self.tz)
        self.night = in_window(local.hour * 60 + local.minute, self.window)
        if self.armed:
            self.nudge = False
            return False
        if self.cockpit:
            r = table.read(self.cockpit, now)
            if r.known and r.value is True:
                self._quiet_from = now
        if self._quiet_from is None:
            self._quiet_from = now
        self.nudge = self.night and (now - self._quiet_from) >= self.nudge_after
        return self.nudge

    def view(self) -> dict:
        since = (datetime.fromtimestamp(self.since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                 if self.since else None)
        return {"armed": self.armed, "since": since, "by": self.by, "nudge": self.nudge, "night": self.night}
