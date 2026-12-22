"""
Purpose: Log Starlink outages.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import time
from typing import Callable

from ..conditions import duration as parse_duration
from ..signals import SignalTable

SOURCE = "builtin:starlink_outage"


class StarlinkOutageLog:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.online_signal: str = cfg.get("online", "starlink.online")
        self.state_signal: str = cfg.get("state", "starlink.state")
        self.min_duration: float = parse_duration(cfg.get("min_duration", "5s"))
        self.was_online: bool | None = None
        self.outage_start: float | None = None
        self.outage_cause: str | None = None
        self.events: list[tuple[str, dict]] = []

    def tick(self, table: SignalTable, now: float) -> None:
        r = table.read(self.online_signal, now)
        if not r.known:
            if self.was_online is False and self.outage_start is not None:
                self._close_outage("signal lost (dish stale)")
            self.was_online = None
            return

        online = bool(r.value)

        if self.was_online is not False and not online:
            sr = table.read(self.state_signal, now)
            self.outage_cause = str(sr.value) if sr.known else "UNKNOWN"
            self.outage_start = self.wall()

        elif self.was_online is False and online and self.outage_start is not None:
            sr = table.read(self.state_signal, now)
            cause = str(sr.value) if sr.known else (self.outage_cause or "UNKNOWN")
            self._close_outage(self.outage_cause or cause)

        self.was_online = online

    def _close_outage(self, cause: str) -> None:
        if self.outage_start is None:
            return
        dur = self.wall() - self.outage_start
        self.outage_start = None
        if dur < self.min_duration:
            return
        minutes = dur / 60.0
        if minutes >= 1:
            dur_text = f"{minutes:.1f} min"
        else:
            dur_text = f"{dur:.0f} s"
        text = f"Starlink outage: {cause} — {dur_text}"
        self.events.append((text, {
            "cause": cause,
            "duration_s": round(dur, 1),
        }))

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def view(self) -> dict:
        return {
            "online": self.was_online,
            "outage_start": self.outage_start,
            "outage_cause": self.outage_cause,
        }
