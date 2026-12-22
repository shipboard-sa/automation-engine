"""
Purpose: Daily check of the phone-alert delivery chain.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, date
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from ..signals import SignalTable


class AlertChain:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.check_day = cfg.get("check_day", 6)
        hh, _, mm = cfg.get("check_time", "08:05").partition(":")
        self.check_hour = int(hh)
        self.check_minute = int(mm or 5)
        self.tz = ZoneInfo(cfg.get("tz", "UTC"))
        self.wall = wall
        self._last_fire_date: date | None = None

        self.key_expiry_warn_days = cfg.get("key_expiry_warn_days", 30)
        self.backup_max_age_h = cfg.get("backup_max_age_h", 36)
        self.pushover_max_age_h = cfg.get("pushover_max_age_h", 36)

        var = Path(cfg.get("var_dir", "var"))
        self.tailscale_state = var / cfg.get("tailscale_state", "tailscale_status.json")
        self.pushover_last_ok = var / cfg.get("pushover_last_ok", "pushover_last_ok")
        self.backup_state = var / cfg.get("backup_state", "backup_last_ok")

    def tick(self, table: SignalTable, now: float) -> dict[str, object]:
        w = self.wall()
        local = datetime.fromtimestamp(w, tz=self.tz)
        today = local.date()

        if self._last_fire_date == today:
            return {"alert_chain.fire": False, "alert_chain.summary": ""}
        if local.weekday() != self.check_day:
            return {"alert_chain.fire": False, "alert_chain.summary": ""}
        if local.hour != self.check_hour or local.minute != self.check_minute:
            return {"alert_chain.fire": False, "alert_chain.summary": ""}

        self._last_fire_date = today
        problems = self._run_checks(w)

        if problems:
            summary = "; ".join(problems)
            return {"alert_chain.fire": True, "alert_chain.summary": summary}
        return {"alert_chain.fire": False, "alert_chain.summary": "all checks passed"}

    def _run_checks(self, wall_now: float) -> list[str]:
        problems: list[str] = []
        problems.extend(self._check_tailscale(wall_now))
        problems.extend(self._check_pushover(wall_now))
        problems.extend(self._check_backup(wall_now))
        return problems

    def _check_tailscale(self, wall_now: float) -> list[str]:
        problems: list[str] = []
        try:
            data = json.loads(self.tailscale_state.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return ["Tailscale state file missing or unreadable"]

        if wall_now - self.tailscale_state.stat().st_mtime > 3600:
            problems.append("Tailscale state not refreshed for over an hour")

        status = data.get("BackendState", "")
        if status != "Running":
            problems.append(f"Tailscale not running (state: {status})")

        expiry = data.get("Self", {}).get("KeyExpiry", "")
        if expiry:
            try:
                exp_dt = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                days_left = (exp_dt.timestamp() - wall_now) / 86400
                if days_left < self.key_expiry_warn_days:
                    problems.append(f"Tailscale key expires in {days_left:.0f} d")
            except (ValueError, OSError):
                problems.append("Tailscale key expiry date unparseable")

        return problems

    def _check_pushover(self, wall_now: float) -> list[str]:
        try:
            raw = self.pushover_last_ok.read_text(encoding="utf-8").strip()
            last_epoch = float(raw)
        except (FileNotFoundError, ValueError, OSError):
            return ["Pushover last-ok file missing or unreadable"]

        age_h = (wall_now - last_epoch) / 3600
        if age_h > self.pushover_max_age_h:
            return [f"Pushover not reached for {age_h:.0f} h (limit {self.pushover_max_age_h} h)"]
        return []

    def _check_backup(self, wall_now: float) -> list[str]:
        try:
            mtime = self.backup_state.stat().st_mtime
        except (FileNotFoundError, OSError):
            return ["Backup state file missing"]

        age_h = (wall_now - mtime) / 3600
        if age_h > self.backup_max_age_h:
            return [f"Backup {age_h:.0f} h old (limit {self.backup_max_age_h} h)"]
        return []


    def name(self) -> str:
        return "alert_chain"

    def render(self, table: SignalTable, now: float, events_24h: list) -> str | None:
        w = self.wall()
        problems = self._run_checks(w)
        if problems:
            detail = "; ".join(problems)
            return f"▸ Alert-chain health\n  UNHEALTHY: {detail}"
        return "▸ Alert-chain health\n  All checks passed"

    def view(self) -> dict:
        return {
            "last_fire_date": str(self._last_fire_date) if self._last_fire_date else None,
        }
