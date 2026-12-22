"""
Purpose: Departure readiness snapshot and AIS voyage data sentence.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Callable

from ..signals import SignalTable

log = logging.getLogger("engine.departure")

NAV_STATUS = {
    "DOCK": 5,
    "ANCHOR": 1,
    "MOTOR": 0,
    "SAIL": 8,
    "AWAY": 5,
}

VESSEL_TYPE = 36
DRAUGHT_M = 0.0

DEST_MAX = 20
DEST_CHAR = re.compile(r"[A-Z0-9 .\-/()'&+:<>#?]")
ETA_FIELDS = (r"[0-9]{6}", r"[0-9]{1,2}", r"[0-9]{1,2}")

DEFAULTS = {
    "soc_min": 90,
    "starter_min_v": 12.2,
    "ais_max_age_s": 120,
}

READINESS_SIGNALS = {
    "soc":            "sk.house_soc",
    "fuel_port":      "sk.fuel_20_level",
    "fuel_stbd":      "sk.fuel_21_level",
    "water_port":     "sk.water_22_level",
    "water_stbd":     "sk.water_23_level",
    "starter_main":   "sk.starter_yanmar_v",
    "starter_genset": "sk.starter_genset_v",
    "ais":            "sk.ais_own_pos",
    "shore":          "sk.shore_available",
}


def _nmea_checksum(sentence: str) -> str:
    cs = 0
    for c in sentence:
        cs ^= ord(c)
    return f"{cs:02X}"


def compose_status_vsd(nav_status: int) -> str:
    body = f"ECVSD,,,,,,,,{int(nav_status)},"
    return f"${body}*{_nmea_checksum(body)}\r\n"


def check_destination(destination: str) -> str:
    dest = destination.strip().upper()[:DEST_MAX].rstrip()
    if not dest:
        raise ValueError("cannot send voyage data: the destination is blank")
    bad = sorted({c for c in dest if not DEST_CHAR.fullmatch(c)})
    if bad:
        raise ValueError(f"cannot send voyage data: the destination has {', '.join(map(repr, bad))}, which AIS "
                         "voyage data cannot carry. Use letters, numbers, spaces and . - / ( ) ' & + : < > # ? "
                         "- no commas.")
    return dest


class DepartureReadiness:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.dry_run: bool = cfg.get("dry_run", True)
        self.serial_port: str = cfg.get("serial_port", "/dev/ttyAMA0")
        self.soc_min: float = cfg.get("soc_min", DEFAULTS["soc_min"])
        self.starter_min_v: float = cfg.get("starter_min_v", DEFAULTS["starter_min_v"])
        self.ais_max_age_s: float = cfg.get("ais_max_age_s", DEFAULTS["ais_max_age_s"])
        sig_overrides: dict = cfg.get("signals", {})
        self._signals = {k: sig_overrides.get(k, v) for k, v in READINESS_SIGNALS.items()}
        self._last_readiness: dict | None = None
        self._last_vsd: dict | None = None

    def readiness(self, table: SignalTable, mode: str, active_alarms: list,
                  bilge_view: dict, now: float) -> dict:
        checks: dict[str, dict] = {}

        def _read(key: str) -> tuple:
            sig = self._signals.get(key)
            if not sig:
                return None, None, False
            r = table.read(sig, now)
            return r.value, r.age, r.known

        val, age, known = _read("soc")
        if known and val is not None:
            pct = round(val * 100 if val <= 1 else val, 1)
            checks["soc"] = {"value": pct, "unit": "%", "ok": pct >= self.soc_min,
                             "threshold": self.soc_min}
        else:
            checks["soc"] = {"value": None, "ok": False, "reason": "signal unknown"}

        for key in ("fuel_port", "fuel_stbd", "water_port", "water_stbd"):
            val, age, known = _read(key)
            if known and val is not None:
                pct = round(val * 100 if val <= 1 else val, 1)
                checks[key] = {"value": pct, "unit": "%", "ok": True}
            else:
                checks[key] = {"value": None, "ok": False, "reason": "signal unknown"}

        for key, label in (("starter_main", "Yanmar"), ("starter_genset", "genset")):
            val, age, known = _read(key)
            if known and val is not None:
                v = round(val, 1)
                checks[key] = {"value": v, "unit": "V", "ok": v >= self.starter_min_v,
                               "threshold": self.starter_min_v, "label": label}
            else:
                checks[key] = {"value": None, "ok": False, "reason": "signal unknown",
                               "label": label}

        val, age, known = _read("ais")
        if known and age is not None:
            fresh = age < self.ais_max_age_s
            checks["ais_transmitting"] = {"ok": fresh, "age_s": round(age, 1),
                                          "threshold_s": self.ais_max_age_s}
        else:
            checks["ais_transmitting"] = {"ok": False, "reason": "no own-ship VDO"}

        val, age, known = _read("shore")
        if known:
            disconnected = not val
            checks["shore_disconnected"] = {"ok": disconnected, "shore_available": bool(val)}
        else:
            checks["shore_disconnected"] = {"ok": False, "reason": "signal unknown"}

        pumps = bilge_view.get("pumps", {})
        any_running = any(p.get("running") for p in pumps.values())
        checks["bilge_clear"] = {"ok": not any_running, "pumps": pumps}

        alarm_count = len(active_alarms)
        checks["alerts_clear"] = {"ok": alarm_count == 0, "active_count": alarm_count}

        checks["mode"] = {"value": mode, "nav_status": NAV_STATUS.get(mode, 15)}

        result = {"ts": now, "checks": checks,
                  "all_ok": all(c.get("ok", False) for c in checks.values()
                                if "ok" in c and c is not checks.get("mode"))}
        self._last_readiness = result
        return result

    def compose_vsd(self, destination: str, eta_utc: str, pob: int,
                    nav_status: int | None = None, mode: str | None = None) -> str:
        if nav_status is None:
            nav_status = NAV_STATUS.get(mode or "DOCK", 5)
        dest = check_destination(destination)
        eta_time, eta_day, eta_month = _parse_eta(eta_utc)
        body = f"ECVSD,{VESSEL_TYPE},{DRAUGHT_M},{pob},{dest},{eta_time},{eta_day},{eta_month},{nav_status},0"
        cs = _nmea_checksum(body)
        return f"${body}*{cs}\r\n"

    def send_vsd(self, sentence: str) -> dict:
        if self.dry_run:
            log.info("departure VSD DRY RUN: %s", sentence.strip())
            self._last_vsd = {"sentence": sentence.strip(), "dry_run": True,
                              "ts": self.wall()}
            return {"ok": True, "dry_run": True, "sentence": sentence.strip()}
        try:
            with open(self.serial_port, "w") as f:
                f.write(sentence)
                f.flush()
            log.info("departure VSD SENT: %s", sentence.strip())
            self._last_vsd = {"sentence": sentence.strip(), "dry_run": False,
                              "ts": self.wall()}
            return {"ok": True, "dry_run": False, "sentence": sentence.strip()}
        except OSError as exc:
            log.error("departure VSD WRITE FAILED: %s — %s", sentence.strip(), exc)
            return {"ok": False, "error": str(exc), "sentence": sentence.strip()}

    def view(self) -> dict:
        return {
            "last_readiness": self._last_readiness,
            "last_vsd": self._last_vsd,
        }


def _parse_eta(eta: str) -> tuple[str, str, str]:
    try:
        fields = _split_eta(eta.strip())
    except (ValueError, IndexError):
        fields = None
    if fields is None or not all(re.fullmatch(p, v) for p, v in zip(ETA_FIELDS, fields)):
        raise ValueError(f"cannot send voyage data: the ETA {eta[:40]!r} is not a date and time")
    return fields


def _split_eta(eta: str) -> tuple[str, str, str] | None:
    if "T" in eta:
        from datetime import datetime, timezone
        try:
            dt = datetime.fromisoformat(eta.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%H%M%S"), dt.strftime("%d"), dt.strftime("%m")
        except ValueError:
            pass
        date_part, time_part = eta.split("T")
        time_part = time_part.rstrip("Z").replace(":", "")
        if len(time_part) < 6:
            time_part = time_part + "00"
        parts = date_part.split("-")
        return time_part[:6], parts[2], parts[1]
    if "-" in eta and " " in eta:
        date_part, time_part = eta.split(" ", 1)
        time_part = time_part.replace(":", "") + "00"
        parts = date_part.split("-")
        return time_part[:6], parts[2], parts[1]
    if "/" in eta:
        date_part, time_part = eta.split(" ", 1)
        time_part = time_part.replace(":", "") + "00"
        mm, dd = date_part.split("/")
        return time_part[:6], dd, mm
    parts = eta.split(",")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    return None
