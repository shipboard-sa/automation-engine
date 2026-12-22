"""
Purpose: Daily digest of engine activity.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import time
from datetime import datetime, date
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from ..signals import SignalTable


class SectionProvider(Protocol):
    def name(self) -> str: ...
    def render(self, table: SignalTable, now: float, events_24h: list) -> str | None: ...


class DailyLogDigest:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        hh, _, mm = cfg.get("time", "07:00").partition(":")
        self.fire_hour = int(hh)
        self.fire_minute = int(mm or 0)
        self.tz = ZoneInfo(cfg.get("tz", "UTC"))
        self.wall = wall
        self._last_fire_date: date | None = None
        self._extra_sections: list[SectionProvider] = []
        self.events: list[tuple[str, dict]] = []
        self._event_log: list[dict] = []

        self.position_signal: str = cfg.get("position", "sk.position")
        self.baro_signal: str = cfg.get("baro", "sk.baro_hpa")
        self.fuel_port_signal: str = cfg.get("fuel_port", "sk.fuel_20_level")
        self.fuel_stbd_signal: str = cfg.get("fuel_stbd", "sk.fuel_21_level")
        self.water_port_signal: str = cfg.get("water_port", "sk.water_22_level")
        self.water_stbd_signal: str = cfg.get("water_stbd", "sk.water_23_level")
        self.house_soc_signal: str = cfg.get("house_soc", "sk.house_soc")
        self.house_current_signal: str = cfg.get("house_current", "sk.house_current")
        self.shore_signal: str = cfg.get("shore", "sk.shore_available")
        self.solar_signals: list[str] = cfg.get("solar", ["sk.pv278_w", "sk.pv279_w", "sk.pv291_w"])
        self.wan_signal: str = cfg.get("wan", "net.active_wan")

    def register_section(self, provider: SectionProvider) -> None:
        self._extra_sections.append(provider)

    def record_event(self, ev: dict) -> None:
        self._event_log.append(ev)

    def tick(self, table: SignalTable, now: float) -> None:
        w = self.wall()
        local = datetime.fromtimestamp(w, tz=self.tz)
        today = local.date()

        if self._last_fire_date == today:
            return
        if local.hour != self.fire_hour or local.minute != self.fire_minute:
            return

        self._last_fire_date = today
        digest = self._build(table, now, local)
        self.events.append((digest, {"digest": True, "date": str(today)}))
        self._event_log = [e for e in self._event_log
                           if e.get("ts", 0) > w - 48 * 3600]

    def _build(self, table: SignalTable, now: float, local: datetime) -> str:
        w = self.wall()
        cutoff = w - 24 * 3600
        recent = [e for e in self._event_log if e.get("ts", 0) >= cutoff]

        lines = [f"Daily Log — {local.strftime('%A %d %b %Y %H:%M %Z')}"]
        lines.append("")

        lines.append(self._section_position(table, now))
        lines.append(self._section_tanks(table, now))
        lines.append(self._section_power(table, now))
        lines.append(self._section_alarms(recent))
        lines.append(self._section_wan(table, now, recent))

        for sp in self._extra_sections:
            block = sp.render(table, now, recent)
            if block:
                lines.append(block)

        return "\n".join(lines)

    def _read_val(self, table: SignalTable, signal: str, now: float, fmt: str = ".0f",
                  suffix: str = "") -> str:
        r = table.read(signal, now)
        if not r.known or r.value is None:
            return "—"
        try:
            return f"{float(r.value):{fmt}}{suffix}"
        except (ValueError, TypeError):
            return str(r.value)

    def _section_position(self, table: SignalTable, now: float) -> str:
        lines = ["▸ Position + weather"]
        r = table.read(self.position_signal, now)
        if r.known and r.value is not None:
            v = r.value
            if isinstance(v, dict):
                lat = v.get("latitude", v.get("lat"))
                lon = v.get("longitude", v.get("lon"))
                if lat is not None and lon is not None:
                    lines.append(f"  {float(lat):.4f}°N  {float(lon):.4f}°W")
                else:
                    lines.append(f"  {v}")
            else:
                lines.append(f"  {v}")
        else:
            lines.append("  Position: —")

        baro = self._read_val(table, self.baro_signal, now, ".1f", " hPa")
        lines.append(f"  Barometer: {baro}")
        return "\n".join(lines)

    def _section_tanks(self, table: SignalTable, now: float) -> str:
        fp = self._read_val(table, self.fuel_port_signal, now, ".0f", "%")
        fs = self._read_val(table, self.fuel_stbd_signal, now, ".0f", "%")
        wp = self._read_val(table, self.water_port_signal, now, ".0f", "%")
        ws = self._read_val(table, self.water_stbd_signal, now, ".0f", "%")
        return (f"▸ Tanks\n"
                f"  Fuel:  port {fp}  stbd {fs}\n"
                f"  Water: port {wp}  stbd {ws}")

    def _section_power(self, table: SignalTable, now: float) -> str:
        soc = self._read_val(table, self.house_soc_signal, now, ".0f", "%")
        current = self._read_val(table, self.house_current_signal, now, ".1f", " A")
        shore_r = table.read(self.shore_signal, now)
        shore = "yes" if (shore_r.known and shore_r.value) else "no" if shore_r.known else "—"

        solar_total = 0.0
        solar_known = False
        for sig in self.solar_signals:
            r = table.read(sig, now)
            if r.known and r.value is not None:
                try:
                    solar_total += float(r.value)
                    solar_known = True
                except (ValueError, TypeError):
                    pass
        solar_str = f"{solar_total:.0f} W" if solar_known else "—"

        return (f"▸ Power\n"
                f"  House SoC: {soc}  current: {current}\n"
                f"  Shore: {shore}  solar now: {solar_str}")

    def _section_alarms(self, recent: list[dict]) -> str:
        counts: dict[str, int] = {}
        summaries: list[str] = []
        for e in recent:
            kind = e.get("kind")
            sev = e.get("severity")
            if kind == "alarm" and sev in ("EMERGENCY", "ALARM"):
                key = f"{sev} {e.get('source', '?')}"
                counts[key] = counts.get(key, 0) + 1
            elif kind == "ack":
                counts["ack"] = counts.get("ack", 0) + 1
            elif kind == "clear" and sev in ("EMERGENCY", "ALARM"):
                counts["clear"] = counts.get("clear", 0) + 1

        if not counts:
            return "▸ Alarms (24 h)\n  None"

        lines = ["▸ Alarms (24 h)"]
        for key, n in sorted(counts.items()):
            lines.append(f"  {key}: {n}")
        return "\n".join(lines)

    def _section_wan(self, table: SignalTable, now: float, recent: list[dict]) -> str:
        wan = self._read_val(table, self.wan_signal, now)
        failovers = sum(1 for e in recent if e.get("kind") == "wan_transition")
        outages = sum(1 for e in recent if e.get("kind") == "starlink_outage")
        parts = [f"  Active: {wan}"]
        if failovers:
            parts.append(f"  Failovers: {failovers}")
        if outages:
            parts.append(f"  Starlink outages: {outages}")
        return "▸ WAN\n" + "\n".join(parts)

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def view(self) -> dict:
        return {
            "last_fire_date": str(self._last_fire_date) if self._last_fire_date else None,
            "event_log_size": len(self._event_log),
        }
