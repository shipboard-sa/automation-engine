"""
Purpose: Feed engine hours to a maintenance application.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Callable

from ..signals import SignalTable

log = logging.getLogger("engine.hours_feed")

SOURCE = "boat-automation"
ENGINE_ID = "main"


class HoursFeed:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time,
                 post_fn: Callable[[str, str, dict], int] | None = None):
        cfg = cfg or {}
        self.rpm_signal: str = cfg.get("rpm", "sk.yanmar_rpm")
        self.hours_signal: str = cfg.get("hours", "sk.yanmar_hours")
        self.rpm_threshold: float = cfg.get("rpm_threshold", 200)
        self.cooldown: float = cfg.get("cooldown", 60)
        self.mxinv_url: str = cfg.get("mxinv_url", "http://localhost:8000")
        self.token_env: str = cfg.get("token_env", "MXINV_EVENTS_TOKEN")
        self.dry_run: bool = cfg.get("dry_run", True)
        self.wall = wall
        self._post_fn = post_fn

        self._running = False
        self._above_since: float | None = None
        self._below_since: float | None = None
        self._session_start_wall: float | None = None
        self._session_start_hours: float | None = None
        self._last_hours: float | None = None
        self.events: list[tuple[str, dict]] = []

    def _post(self, method: str, path: str, body: dict) -> int:
        if self._post_fn:
            return self._post_fn(method, path, body)
        import os
        token = os.environ.get(self.token_env)
        url = self.mxinv_url.rstrip("/") + path
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def _send_async(self, method: str, path: str, body: dict, label: str) -> None:
        if self.dry_run:
            log.info("hours_feed DRY RUN %s %s: %s", method, path, body)
            return
        def _do():
            try:
                status = self._post(method, path, body)
                if 200 <= status < 300:
                    log.info("hours_feed %s -> %d", label, status)
                else:
                    log.warning("hours_feed %s -> %d (will retry on next stop)", label, status)
            except OSError as e:
                log.warning("hours_feed %s failed: %s (will retry on next stop)", label, e)
        if self._post_fn:
            _do()
        else:
            threading.Thread(target=_do, daemon=True).start()

    def tick(self, table: SignalTable, now: float) -> dict[str, object]:
        rpm_r = table.read(self.rpm_signal, now)
        hours_r = table.read(self.hours_signal, now)
        if hours_r.known and hours_r.value is not None:
            self._last_hours = float(hours_r.value)

        if not rpm_r.known or rpm_r.value is None:
            return {}

        rpm = float(rpm_r.value)
        above = rpm > self.rpm_threshold

        if above:
            self._below_since = None
            if not self._running:
                self._running = True
                self._above_since = now
                self._session_start_wall = self.wall()
                self._session_start_hours = self._last_hours
                self.events.append(("engine START detected (RPM above threshold)",
                                    {"engine": ENGINE_ID, "running": True}))
                self._send_async("POST", "/api/logbook/engine",
                                 {"on": True, "hours": self._last_hours, "source": SOURCE},
                                 "engine start")
        else:
            if self._running:
                if self._below_since is None:
                    self._below_since = now
                elif now - self._below_since >= self.cooldown:
                    self._stop(now)

        return {}

    def _stop(self, now: float) -> None:
        end_wall = self.wall()
        end_hours = self._last_hours
        session_hours = None
        if self._session_start_hours is not None and end_hours is not None:
            session_hours = round(end_hours - self._session_start_hours, 2)
        session_minutes = None
        if self._session_start_wall is not None:
            session_minutes = round((end_wall - self._session_start_wall) / 60.0, 1)

        data = {"engine": ENGINE_ID, "running": False,
                "cumulative_hours": end_hours,
                "session_start": _iso(self._session_start_wall),
                "session_end": _iso(end_wall),
                "session_hours": session_hours,
                "session_minutes": session_minutes}
        hours_str = f"{end_hours:.1f} h" if end_hours is not None else "unknown"
        session_str = f", session {session_hours:.2f} h" if session_hours is not None else ""
        self.events.append((f"engine STOP detected - {hours_str} cumulative{session_str}", data))
        self._send_async("POST", "/api/logbook/engine",
                         {"on": False, "hours": end_hours, "source": SOURCE},
                         "engine stop")
        if end_hours is not None:
            self._send_async("PUT", f"/api/telemetry/{ENGINE_ID}/reading",
                             {"hours": round(end_hours, 2)},
                             "hours reading")
        self._running = False
        self._above_since = None
        self._below_since = None
        self._session_start_wall = None
        self._session_start_hours = None

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev


def _iso(wall: float | None) -> str | None:
    if wall is None:
        return None
    return datetime.fromtimestamp(wall, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
