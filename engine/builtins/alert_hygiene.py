"""
Purpose: Weekly report of noisy and stale alarms.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

from ..signals import SignalTable


SIGNALS = ("alert_hygiene.fire", "alert_hygiene.summary")
SUNDAY = 6


class AlertHygiene:
    def __init__(self, cfg: dict | None, wall=None):
        cfg = cfg or {}
        self.fire_hour: int = cfg.get("hour", 8)
        self.tz = ZoneInfo(cfg.get("tz", "UTC"))
        self.wall = wall
        self._last_fire_date: date | None = None
        self._event_log: list[dict] = []
        self.events: list[tuple[str, dict]] = []
        self._last_summary: str = ""

    def record_event(self, ev: dict) -> None:
        self._event_log.append(ev)

    def tick(self, table: SignalTable, now: float) -> dict[str, object]:
        out: dict[str, object] = {}
        w = self.wall() if self.wall else now
        local = datetime.fromtimestamp(w, tz=self.tz)
        today = local.date()

        if local.weekday() != SUNDAY or local.hour != self.fire_hour:
            out["alert_hygiene.fire"] = False
            return out
        if self._last_fire_date == today:
            out["alert_hygiene.fire"] = False
            return out

        self._last_fire_date = today
        cutoff = w - 7 * 24 * 3600
        recent = [e for e in self._event_log if e.get("ts", 0) >= cutoff]

        tally = self._tally(recent, w)
        summary = self._format_summary(tally)
        detail = self._format_detail(tally)
        self._last_summary = summary

        out["alert_hygiene.fire"] = True
        out["alert_hygiene.summary"] = summary
        self.events.append((detail, {"digest": True, "date": str(today)}))

        self._event_log = [e for e in self._event_log if e.get("ts", 0) > w - 8 * 24 * 3600]
        return out

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev


    def name(self) -> str:
        return "alert_hygiene"

    def render(self, table: SignalTable, now: float, events_24h: list) -> str | None:
        w = self.wall() if self.wall else now
        cutoff = w - 7 * 24 * 3600
        recent = [e for e in self._event_log if e.get("ts", 0) >= cutoff]
        tally = self._tally(recent, w)

        if not tally:
            return "▸ Alert hygiene (7 d)\n  Clean — no alarm activity"

        lines = ["▸ Alert hygiene (7 d)"]
        total_fires = sum(t["fires"] for t in tally.values())
        total_acks = sum(t["acks"] for t in tally.values())
        flap_count = sum(1 for t in tally.values() if t["flaps"] > 0)
        lines.append(f"  {total_fires} fires, {total_acks} acks, {flap_count} flapping rules")
        top = sorted(tally.items(), key=lambda kv: kv[1]["fires"], reverse=True)[:5]
        for rule_id, counts in top:
            parts = [f"{counts['fires']}f"]
            if counts["acks"]:
                parts.append(f"{counts['acks']}a")
            if counts["flaps"]:
                parts.append(f"{counts['flaps']}flap")
            lines.append(f"  {rule_id}: {'/'.join(parts)}")
        return "\n".join(lines)


    @staticmethod
    def _tally(events: list[dict], wall: float) -> dict[str, dict]:
        counts: dict[str, dict] = defaultdict(lambda: {"fires": 0, "acks": 0, "clears": 0, "flaps": 0, "fire_days": defaultdict(int)})
        for e in events:
            kind = e.get("kind")
            source = e.get("source", "")
            if kind == "alarm" and e.get("severity") in ("EMERGENCY", "ALARM", "NOTICE"):
                rule_id = source.replace("rule:", "")
                if rule_id:
                    counts[rule_id]["fires"] += 1
                    ts = e.get("ts", 0)
                    day_key = datetime.fromtimestamp(ts).date().isoformat() if ts else "?"
                    counts[rule_id]["fire_days"][day_key] += 1
            elif kind == "ack":
                rule_id = e.get("data", {}).get("rule_id") or source.replace("ack:", "")
                if rule_id:
                    counts[rule_id]["acks"] += 1
            elif kind == "clear":
                rule_id = source.replace("rule:", "")
                if rule_id:
                    counts[rule_id]["clears"] += 1

        for rule_id, c in counts.items():
            c["flaps"] = sum(1 for day, n in c["fire_days"].items() if n >= 2)

        return dict(counts)

    @staticmethod
    def _format_summary(tally: dict[str, dict]) -> str:
        if not tally:
            return "clean — no alarm activity in 7 d"
        total_fires = sum(t["fires"] for t in tally.values())
        flap_count = sum(1 for t in tally.values() if t["flaps"] > 0)
        parts = [f"{total_fires} fires across {len(tally)} rules"]
        if flap_count:
            parts.append(f"{flap_count} flapping")
        return ", ".join(parts)

    @staticmethod
    def _format_detail(tally: dict[str, dict]) -> str:
        if not tally:
            return "ALERT HYGIENE (7 d): clean — no alarm activity"
        lines = ["ALERT HYGIENE (7-day digest)"]
        for rule_id, c in sorted(tally.items(), key=lambda kv: kv[1]["fires"], reverse=True):
            parts = [f"{c['fires']} fires"]
            if c["acks"]:
                parts.append(f"{c['acks']} acks")
            if c["clears"]:
                parts.append(f"{c['clears']} clears")
            if c["flaps"]:
                parts.append(f"{c['flaps']}d flapping")
            lines.append(f"  {rule_id}: {', '.join(parts)}")
        return "\n".join(lines)

    def view(self) -> dict:
        return {
            "last_fire_date": str(self._last_fire_date) if self._last_fire_date else None,
            "event_log_size": len(self._event_log),
            "last_summary": self._last_summary,
        }
