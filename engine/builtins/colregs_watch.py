"""
Purpose: AIS collision screening (advisory only; no substitute for a lookout).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from ..signals import SignalTable

log = logging.getLogger("engine.colregs_watch")

SOURCE = "WF-808-COLREGS"
DEFAULT_SCAN_INTERVAL = 30.0
DEFAULT_MAX_RANGE_NM = 6.0
DEFAULT_STALE_POSITION_S = 180
DEFAULT_MIN_TARGET_SOG_KN = 0.5
DEFAULT_UNDERWAY_SOG_KN = 2.0
DEFAULT_UNDERWAY_AVG_MIN = 2
DEFAULT_BUDDY_CPA_NM = 0.1

NM_PER_DEG_LAT = 60.0
MS_TO_KN = 1.943844
RAD_TO_DEG = 57.29578

NAV_ANCHORED = {"anchored", "moored", "aground"}
NAV_FISHING = {"fishing"}
NAV_NUC = {"not under command"}
NAV_RAM = {"restricted maneuverability", "restricted manoeuvrability"}
NAV_CONSTRAINED = {"constrained by her draught", "constrained by draught"}
NAV_SAILING = {"under sail", "sailing"}

PLEASURE_CRAFT = 36
SAILING_VESSEL = 37

STERN_ARC = 112.5
HEAD_ON_CONE = 10.0
RECIPROCAL_MIN = 170.0
RECIPROCAL_MAX = 190.0

VHF_CH16_MHZ = 156.800
VHF_CH13_MHZ = 156.650
VHF_ACK_WINDOW_S = 180

_BEARING_TERMS = [
    (0,    7.5,   "dead ahead"),
    (7.5,  15,    "fine on the {side} bow"),
    (15,   60,    "broad on the {side} bow"),
    (60,   120,   "abeam to {side}"),
    (120,  165,   "on the {side} quarter"),
    (165,  180,   "dead astern"),
]


def _bearing_text(rel_bearing_deg: float) -> str:
    b = rel_bearing_deg % 360
    side = "starboard" if b <= 180 else "port"
    angle = b if b <= 180 else 360 - b
    for lo, hi, template in _BEARING_TERMS:
        if lo <= angle < hi:
            return template.format(side=side)
    return f"bearing {rel_bearing_deg:.0f}°"


def _aspect_text(our_bearing_from_target: float) -> str:
    b = our_bearing_from_target % 360
    side = "starboard" if b <= 180 else "port"
    angle = b if b <= 180 else 360 - b
    if angle < 15:
        return "bow-on"
    elif angle < 60:
        return f"{side} bow"
    elif angle < 120:
        return f"{side} beam"
    elif angle < 165:
        return f"{side} quarter"
    else:
        return "stern"


def _normalize_angle(deg: float) -> float:
    return deg % 360


def _angle_diff(a: float, b: float) -> float:
    d = (a - b) % 360
    return d if d <= 180 else d - 360


def _heading_diff_unsigned(a: float, b: float) -> float:
    return abs(_angle_diff(a, b))


def compute_cpa_tcpa(
    own_lat: float, own_lon: float, own_cog: float, own_sog_kn: float,
    tgt_lat: float, tgt_lon: float, tgt_cog: float, tgt_sog_kn: float,
) -> tuple[float, float, float]:
    cos_lat = math.cos(math.radians(own_lat))
    dx = (tgt_lon - own_lon) * NM_PER_DEG_LAT * cos_lat
    dy = (tgt_lat - own_lat) * NM_PER_DEG_LAT
    rng = math.hypot(dx, dy)

    own_cog_r = math.radians(own_cog)
    tgt_cog_r = math.radians(tgt_cog)
    own_vx = own_sog_kn * math.sin(own_cog_r)
    own_vy = own_sog_kn * math.cos(own_cog_r)
    tgt_vx = tgt_sog_kn * math.sin(tgt_cog_r)
    tgt_vy = tgt_sog_kn * math.cos(tgt_cog_r)

    dvx = tgt_vx - own_vx
    dvy = tgt_vy - own_vy
    dv2 = dvx * dvx + dvy * dvy
    if dv2 < 1e-12:
        return rng, rng, 0.0

    dot = dx * dvx + dy * dvy
    tcpa_h = -dot / dv2
    tcpa_min = tcpa_h * 60.0

    cpx = dx + dvx * tcpa_h
    cpy = dy + dvy * tcpa_h
    cpa = math.hypot(cpx, cpy)

    return rng, cpa, tcpa_min


def _bearing_from_own(own_lat: float, own_lon: float, tgt_lat: float, tgt_lon: float) -> float:
    cos_lat = math.cos(math.radians(own_lat))
    dx = (tgt_lon - own_lon) * cos_lat
    dy = tgt_lat - own_lat
    return _normalize_angle(math.degrees(math.atan2(dx, dy)))


def _relative_bearing(own_cog: float, true_bearing: float) -> float:
    return _normalize_angle(true_bearing - own_cog)


def _suggested_turn(own_cog: float, own_sog_kn: float, tgt_lat: float, tgt_lon: float,
                    tgt_cog: float, tgt_sog_kn: float, own_lat: float, own_lon: float,
                    safe_cpa_nm: float) -> int | None:
    for delta in range(10, 181, 5):
        new_cog = _normalize_angle(own_cog + delta)
        _, cpa, tcpa = compute_cpa_tcpa(
            own_lat, own_lon, new_cog, own_sog_kn,
            tgt_lat, tgt_lon, tgt_cog, tgt_sog_kn,
        )
        if cpa >= safe_cpa_nm and tcpa > 0:
            return delta
    return None


def classify_vessel(nav_status: str | None, ship_type: int | None) -> str:
    ns = (nav_status or "").lower().strip()
    if ns in NAV_NUC:
        return "nuc"
    if ns in NAV_RAM:
        return "ram"
    if ns in NAV_CONSTRAINED:
        return "constrained"
    if ns in NAV_FISHING:
        if ship_type in (PLEASURE_CRAFT, SAILING_VESSEL):
            return "sport_fishing"
        return "fishing"
    if ns in NAV_SAILING:
        return "sailing"
    return "power"


_HIERARCHY = {"power": 0, "sport_fishing": 0, "sailing": 1, "fishing": 2, "constrained": 3, "nuc": 4, "ram": 4}


def classify_encounter(
    own_category: str, own_cog: float,
    tgt_category: str, tgt_cog: float,
    rel_bearing_to_target: float,
    our_bearing_from_target: float,
    own_wind_deg: float | None,
) -> dict:

    if our_bearing_from_target is not None:
        tgt_rel = _normalize_angle(our_bearing_from_target)
        tgt_angle = tgt_rel if tgt_rel <= 180 else 360 - tgt_rel
        if tgt_angle > STERN_ARC:
            return {
                "rule": 13,
                "encounter": "We are overtaking",
                "give_way": "own",
                "description": "Rule 13 (overtaking) — overtaking vessel keeps clear regardless of sail or power",
            }

    own_rel = _normalize_angle(rel_bearing_to_target)
    own_angle = own_rel if own_rel <= 180 else 360 - own_rel
    if own_angle > STERN_ARC:
        return {
            "rule": 13,
            "encounter": "Target is overtaking us",
            "give_way": "target",
            "description": "Rule 13 (overtaking) — she keeps clear",
        }

    own_rank = _HIERARCHY.get(own_category, 0)
    tgt_rank = _HIERARCHY.get(tgt_category, 0)

    if own_rank != tgt_rank:
        if own_rank < tgt_rank:
            return {
                "rule": 18,
                "encounter": f"Power vs privileged vessel ({tgt_category})",
                "give_way": "own",
                "description": f"Rule 18 — we keep clear of {tgt_category} vessel",
            }
        else:
            return {
                "rule": 18,
                "encounter": f"Privileged vessel ({own_category}) vs {tgt_category}",
                "give_way": "target",
                "description": f"Rule 18 — she keeps clear of us ({own_category})",
            }

    if own_category in ("power", "sport_fishing") and tgt_category in ("power", "sport_fishing"):
        hdiff = _heading_diff_unsigned(own_cog, tgt_cog)

        if RECIPROCAL_MIN <= hdiff <= RECIPROCAL_MAX and own_angle < HEAD_ON_CONE:
            return {
                "rule": 14,
                "encounter": "Head-on meeting",
                "give_way": "both",
                "description": "Rule 14 (head-on) — both alter course to starboard",
            }

        if own_rel < 180:
            return {
                "rule": 15,
                "encounter": "Crossing — target on our starboard side",
                "give_way": "own",
                "description": "Rule 15 (crossing) — target on starboard, we give way (avoid crossing ahead)",
            }
        else:
            return {
                "rule": 15,
                "encounter": "Crossing — target on our port side",
                "give_way": "target",
                "description": "Rule 15 (crossing) — target on port, she gives way",
            }

    if own_category == "sailing" and tgt_category == "sailing":
        return _classify_sail_vs_sail(own_cog, tgt_cog, rel_bearing_to_target, own_wind_deg)

    return {
        "rule": 2,
        "encounter": "Unclassified encounter",
        "give_way": "unknown",
        "description": "Rule 2 — both vessels responsible for avoiding collision",
    }


def _classify_sail_vs_sail(own_cog: float, tgt_cog: float, rel_bearing: float,
                           own_wind_deg: float | None) -> dict:
    if own_wind_deg is None:
        return {
            "rule": 12,
            "encounter": "Sail vs sail — wind data unavailable",
            "give_way": "unknown",
            "description": "Rule 12 (sail vs sail) — cannot determine tacks without wind data",
        }

    own_port_tack = own_wind_deg >= 180
    wind_true_approx = _normalize_angle(own_cog + own_wind_deg)
    tgt_wind_angle = _normalize_angle(wind_true_approx - tgt_cog)
    tgt_port_tack = tgt_wind_angle >= 180

    if own_port_tack != tgt_port_tack:
        if own_port_tack:
            return {
                "rule": 12,
                "encounter": "Sail vs sail — opposite tacks (we are port tack)",
                "give_way": "own",
                "description": "Rule 12(a)(i) — port tack gives way to starboard tack",
            }
        else:
            return {
                "rule": 12,
                "encounter": "Sail vs sail — opposite tacks (we are starboard tack)",
                "give_way": "target",
                "description": "Rule 12(a)(i) — she is port tack, gives way to us",
            }

    if rel_bearing < 180:
        return {
            "rule": 12,
            "encounter": "Sail vs sail — same tack, target to windward",
            "give_way": "target",
            "description": "Rule 12(a)(ii) — same tack, windward vessel gives way",
        }
    else:
        return {
            "rule": 12,
            "encounter": "Sail vs sail — same tack, we are to windward",
            "give_way": "own",
            "description": "Rule 12(a)(ii) — same tack, windward vessel (us) gives way",
        }


class _Target:
    __slots__ = ("mmsi", "name", "last_alert_time", "last_alert_cpa", "last_alert_tier",
                 "dismissed", "dismiss_cpa", "vhf_acked", "gone_since")

    def __init__(self, mmsi: str):
        self.mmsi = mmsi
        self.name: str = ""
        self.last_alert_time: float = 0.0
        self.last_alert_cpa: float | None = None
        self.last_alert_tier: str = ""
        self.dismissed: bool = False
        self.dismiss_cpa: float | None = None
        self.vhf_acked: bool = False
        self.gone_since: float = 0.0


class ColregsWatch:

    def __init__(self, cfg: dict | None, wall: Callable[[], float] | None = None):
        cfg = cfg or {}
        self.enabled: bool = cfg.get("enabled", True)
        self.dry_run: bool = cfg.get("dry_run", True)
        self.mode: str = cfg.get("mode", "open_water")

        self.scan_interval: float = float(cfg.get("scan_interval_s", DEFAULT_SCAN_INTERVAL))
        self.underway_sog_kn: float = float(cfg.get("underway_sog_kn", DEFAULT_UNDERWAY_SOG_KN))
        self.underway_avg_min: float = float(cfg.get("underway_avg_minutes", DEFAULT_UNDERWAY_AVG_MIN))
        self.max_range_nm: float = float(cfg.get("max_range_nm", DEFAULT_MAX_RANGE_NM))
        self.stale_position_s: float = float(cfg.get("stale_position_s", DEFAULT_STALE_POSITION_S))
        self.min_target_sog_kn: float = float(cfg.get("min_target_sog_kn", DEFAULT_MIN_TARGET_SOG_KN))
        self.buddy_mmsi: set[str] = set(str(m) for m in (cfg.get("buddy_mmsi") or []))
        self.buddy_cpa_nm: float = float(cfg.get("buddy_cpa_nm", DEFAULT_BUDDY_CPA_NM))

        ow = cfg.get("open_water") or {}
        hu = ow.get("headsup") or {}
        self.ow_headsup_small_cpa: float = float(hu.get("small_cpa_nm", 0.5))
        self.ow_headsup_small_tcpa: float = float(hu.get("small_tcpa_min", 20))
        self.ow_headsup_large_cpa: float = float(hu.get("large_cpa_nm", 1.0))
        self.ow_headsup_large_tcpa: float = float(hu.get("large_tcpa_min", 30))
        self.ow_headsup_large_loa: float = float(hu.get("large_loa_m", 50))
        ou = ow.get("urgent") or {}
        self.ow_urgent_cpa: float = float(ou.get("cpa_nm", 0.25))
        self.ow_urgent_tcpa: float = float(ou.get("tcpa_min", 10))

        ww = cfg.get("waterway") or {}
        wu = ww.get("urgent") or {}
        self.ww_urgent_cpa: float = float(wu.get("cpa_nm", 0.05))
        self.ww_urgent_tcpa: float = float(wu.get("tcpa_min", 5))
        self.ww_overtake_loa: float = float(ww.get("overtake_alert_loa_m", 50))
        self.ww_overtake_cpa: float = float(ww.get("overtake_alert_cpa_nm", 0.1))
        self.ww_wrong_side: bool = ww.get("wrong_side_headsup", True)

        ra = cfg.get("realert") or {}
        self.realert_cpa_worsen: float = float(ra.get("cpa_worsen_nm", 0.1))
        self.realert_cooldown: float = float(ra.get("cooldown_min", 15)) * 60.0

        dm = cfg.get("dismiss") or {}
        self.dismiss_worsen: float = float(dm.get("cpa_worsen_threshold_nm", 0.25))

        sk = cfg.get("signalk") or {}
        self.signalk_base: str = sk.get("url", "http://127.0.0.1:3000").rstrip("/")
        token_env = sk.get("token_env", "SIGNALK_TOKEN")
        self._sk_token: str | None = os.environ.get(token_env) if token_env else None

        self._wall = wall or time.time
        self._last_scan: float = 0.0
        self._targets: dict[str, _Target] = {}
        self._events: list[tuple[str, dict, str]] = []
        self._sog_history: list[tuple[float, float]] = []
        self._last_vhf_tx: float = 0.0
        own = str(cfg.get("own_mmsi") or "").strip()
        self._own_mmsi: str | None = own or None
        self._own_key: str | None = None
        self._sk_error_count: int = 0

    def set_mode(self, mode: str) -> dict:
        if mode not in ("open_water", "waterway"):
            return {"ok": False, "error": f"unknown mode: {mode}"}
        prev = self.mode
        self.mode = mode
        if prev != mode:
            self._events.append((
                f"COLREGS mode: {prev} -> {mode}",
                {"prev": prev, "mode": mode},
                "LOG",
            ))
            log.info("colregs_watch: mode %s -> %s", prev, mode)
        return {"ok": True, "mode": mode, "prev": prev}

    def dismiss(self, mmsi: str, now: float) -> dict:
        t = self._targets.get(mmsi)
        if t is None:
            return {"ok": False, "error": f"no tracked target {mmsi}"}
        t.dismissed = True
        t.dismiss_cpa = t.last_alert_cpa
        was = "not alerted yet" if t.last_alert_cpa is None else f"CPA was {t.last_alert_cpa:.2f} nm"
        self._events.append((
            f"COLREGS: {t.name or mmsi} dismissed by crew ({was})",
            {"mmsi": mmsi, "name": t.name, "cpa_at_dismiss": t.last_alert_cpa},
            "LOG",
        ))
        return {"ok": True, "mmsi": mmsi, "dismissed": True}

    def record_vhf_tx(self, frequency_mhz: float, now: float) -> None:
        if frequency_mhz in (VHF_CH16_MHZ, VHF_CH13_MHZ):
            self._last_vhf_tx = now
            log.debug("colregs_watch: VHF tx detected on %.3f MHz at %.1f", frequency_mhz, now)

    def tick(self, table: SignalTable, now: float, boat_mode: str | None = None) -> dict[str, Any]:
        if not self.enabled:
            return {}

        if now - self._last_scan < self.scan_interval:
            return {}

        self._last_scan = now

        if boat_mode in ("ANCHOR", "DOCK"):
            return {}

        own = self._read_own_state(table, now, boat_mode)
        if own is None:
            return {}

        self._update_sog_history(now, own["sog_kn"])
        if not self._is_underway(now):
            return {}

        vessels = self._fetch_vessels()
        if vessels is None:
            return {}

        for mmsi, vdata in vessels.items():
            if mmsi == "self" or self._is_own(mmsi, vdata):
                continue
            self._evaluate_target(mmsi, vdata, own, now)

        self._expire_targets(now)

        return {}

    def drain(self) -> list[tuple[str, dict, str]]:
        out, self._events = self._events, []
        return out

    def view(self) -> dict:
        targets = {}
        for mmsi, t in self._targets.items():
            targets[mmsi] = {
                "name": t.name,
                "last_alert_tier": t.last_alert_tier,
                "last_alert_cpa": t.last_alert_cpa,
                "dismissed": t.dismissed,
                "vhf_acked": t.vhf_acked,
            }
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "mode": self.mode,
            "tracked_targets": len(self._targets),
            "targets": targets,
            "sk_errors": self._sk_error_count,
        }


    def _read_own_state(self, table: SignalTable, now: float,
                        boat_mode: str | None = None) -> dict | None:
        pos_r = table.read("sk.position", now)
        if not pos_r.known:
            return None
        fix = pos_r.value
        if not isinstance(fix, dict):
            return None
        lat = fix.get("latitude")
        lon = fix.get("longitude")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return None

        sog_r = table.read("sk.sog", now)
        sog_kn = sog_r.value if sog_r.known and isinstance(sog_r.value, (int, float)) else 0.0

        cog_r = table.read("sk.cog", now)
        cog = cog_r.value if cog_r.known and isinstance(cog_r.value, (int, float)) else 0.0

        wind_r = table.read("sk.wind_app_deg", now)
        wind_deg = wind_r.value if wind_r.known and isinstance(wind_r.value, (int, float)) else None

        category = "power"
        if boat_mode == "SAIL":
            category = "sailing"

        return {
            "lat": lat, "lon": lon,
            "cog": cog, "sog_kn": sog_kn,
            "wind_deg": wind_deg,
            "category": category,
        }

    def _update_sog_history(self, now: float, sog_kn: float) -> None:
        self._sog_history.append((now, sog_kn))
        cutoff = now - self.underway_avg_min * 60
        self._sog_history = [(t, s) for t, s in self._sog_history if t >= cutoff]

    def _is_underway(self, now: float) -> bool:
        if not self._sog_history:
            return False
        avg = sum(s for _, s in self._sog_history) / len(self._sog_history)
        return avg >= self.underway_sog_kn

    def _is_own(self, key: str, vdata) -> bool:
        if self._own_key and key == self._own_key:
            return True
        own = self._own_mmsi
        if not own:
            return False
        if key == own or key.endswith("mmsi:" + own):
            return True
        return isinstance(vdata, dict) and str(vdata.get("mmsi")) == own

    def _learn_own_key(self, headers: dict[str, str]) -> None:
        if self._own_key:
            return
        try:
            req = urllib.request.Request(f"{self.signalk_base}/signalk/v1/api/self", method="GET", headers=headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                me = json.loads(r.read())
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError):
            return
        if isinstance(me, str) and me.startswith("vessels.") and len(me) > 8:
            self._own_key = me[8:]

    def _fetch_vessels(self) -> dict | None:
        url = f"{self.signalk_base}/signalk/v1/api/vessels"
        try:
            headers: dict[str, str] = {}
            if self._sk_token:
                headers["Authorization"] = f"Bearer {self._sk_token}"
            req = urllib.request.Request(url, method="GET", headers=headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read())
            if self._sk_error_count > 0:
                log.info("colregs_watch: SignalK connection restored")
            self._sk_error_count = 0
            if isinstance(data, dict):
                self._learn_own_key(headers)
                if self._own_mmsi is None:
                    self_data = data.get("self") or data.get("urn:mrn:imo:mmsi:self")
                    if isinstance(self_data, dict):
                        mmsi_val = self_data.get("mmsi")
                        if mmsi_val:
                            self._own_mmsi = str(mmsi_val)
                return data
            return None
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
            self._sk_error_count += 1
            if self._sk_error_count <= 3:
                log.warning("colregs_watch: SignalK vessels fetch failed: %s", exc)
            return None

    def _evaluate_target(self, mmsi: str, vdata: dict, own: dict, now: float) -> None:
        tgt = self._parse_target(mmsi, vdata, now)
        if tgt is None:
            return

        if tgt["sog_kn"] < self.min_target_sog_kn:
            return

        if tgt["nav_status"] and tgt["nav_status"].lower().strip() in NAV_ANCHORED:
            return

        rng, cpa, tcpa_min = compute_cpa_tcpa(
            own["lat"], own["lon"], own["cog"], own["sog_kn"],
            tgt["lat"], tgt["lon"], tgt["cog"], tgt["sog_kn"],
        )

        if rng > self.max_range_nm:
            return

        if tcpa_min < 0:
            t = self._targets.get(mmsi)
            if t and t.last_alert_tier:
                self._events.append((
                    f"COLREGS: {t.name or mmsi} diverging (CPA improving)",
                    {"mmsi": mmsi, "name": t.name, "cpa_nm": round(cpa, 2)},
                    "LOG",
                ))
            return

        if mmsi in self.buddy_mmsi and cpa >= self.buddy_cpa_nm:
            return

        t = self._targets.setdefault(mmsi, _Target(mmsi))
        t.name = tgt["name"]
        t.gone_since = 0

        if self._last_vhf_tx > 0 and abs(now - self._last_vhf_tx) < VHF_ACK_WINDOW_S:
            if t.last_alert_tier and not t.vhf_acked:
                t.vhf_acked = True
                ch = "16/13"
                self._events.append((
                    f"COLREGS: VHF tx detected — implicit ack for {t.name or mmsi}",
                    {"mmsi": mmsi, "name": t.name, "vhf_ack": True},
                    "LOG",
                ))

        tier = self._classify_tier(cpa, tcpa_min, tgt.get("loa_m"), rng, tgt["cog"], own, mmsi)
        if tier is None:
            return

        if not self._should_alert(t, tier, cpa, now):
            return

        if t.dismissed:
            if t.dismiss_cpa is not None and cpa > t.dismiss_cpa + self.dismiss_worsen:
                t.dismissed = False
                t.dismiss_cpa = None
            else:
                return

        if t.vhf_acked and tier == "HEADS-UP" and t.last_alert_tier == "HEADS-UP":
            return

        true_bearing = _bearing_from_own(own["lat"], own["lon"], tgt["lat"], tgt["lon"])
        rel_bearing = _relative_bearing(own["cog"], true_bearing)
        recip_bearing = _normalize_angle(true_bearing + 180)
        our_bearing_from_target = _relative_bearing(tgt["cog"], recip_bearing)

        own_category = self._own_category(own)

        encounter = classify_encounter(
            own_category, own["cog"],
            tgt["category"], tgt["cog"],
            rel_bearing, our_bearing_from_target,
            own["wind_deg"],
        )

        severity = "ALARM" if tier == "URGENT" else "NOTICE"
        alert = self._build_alert(tier, tgt, own, rng, cpa, tcpa_min,
                                  rel_bearing, true_bearing, encounter)

        t.last_alert_time = now
        t.last_alert_cpa = cpa
        t.last_alert_tier = tier

        label = "DRY RUN " if self.dry_run else ""
        self._events.append((
            f"COLREGS {label}{tier}: {alert['summary']}",
            alert["data"],
            severity if not self.dry_run else "LOG",
        ))
        log.info("colregs_watch %s%s: %s (CPA %.2f nm, TCPA %.1f min)",
                 label, tier, tgt["name"] or mmsi, cpa, tcpa_min)

    def _parse_target(self, mmsi: str, vdata: dict, now: float) -> dict | None:
        if not isinstance(vdata, dict):
            return None

        nav = vdata.get("navigation") or {}
        pos_obj = nav.get("position") or {}
        pos_val = pos_obj.get("value") if isinstance(pos_obj, dict) else None
        if not isinstance(pos_val, dict):
            return None
        lat = pos_val.get("latitude")
        lon = pos_val.get("longitude")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return None

        ts = pos_obj.get("timestamp")
        if ts and isinstance(ts, str):
            try:
                from datetime import datetime, timezone
                pos_time = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                age_s = (datetime.now(timezone.utc) - pos_time).total_seconds()
                if age_s > self.stale_position_s:
                    return None
            except (ValueError, TypeError):
                pass

        cog_obj = nav.get("courseOverGroundTrue") or {}
        cog_val = cog_obj.get("value") if isinstance(cog_obj, dict) else None
        if not isinstance(cog_val, (int, float)):
            return None
        cog = math.degrees(cog_val) % 360

        sog_obj = nav.get("speedOverGround") or {}
        sog_val = sog_obj.get("value") if isinstance(sog_obj, dict) else None
        if not isinstance(sog_val, (int, float)):
            return None
        sog_kn = sog_val * MS_TO_KN

        name_val = vdata.get("name") or ""
        if isinstance(name_val, dict):
            name_val = name_val.get("value", "")

        design = vdata.get("design") or {}
        ship_type_obj = design.get("aisShipType") or {}
        ship_type = ship_type_obj.get("value") if isinstance(ship_type_obj, dict) else None
        if isinstance(ship_type, dict):
            ship_type = ship_type.get("id")
        if isinstance(ship_type, str):
            try:
                ship_type = int(ship_type)
            except ValueError:
                ship_type = None

        length = design.get("length") or {}
        loa_obj = length.get("overall") if isinstance(length, dict) else None
        loa_m = None
        if isinstance(loa_obj, dict):
            loa_m = loa_obj.get("value")
        elif isinstance(loa_obj, (int, float)):
            loa_m = loa_obj

        nav_state_obj = nav.get("state") or {}
        nav_status = nav_state_obj.get("value") if isinstance(nav_state_obj, dict) else None
        if isinstance(nav_status, str):
            nav_status = nav_status.strip()
        else:
            nav_status = None

        sensors = vdata.get("sensors") or {}
        ais_obj = sensors.get("ais") or {}
        ais_class_obj = ais_obj.get("class") or {}
        ais_class = ais_class_obj.get("value") if isinstance(ais_class_obj, dict) else None

        category = classify_vessel(nav_status, ship_type if isinstance(ship_type, int) else None)

        return {
            "lat": lat, "lon": lon,
            "cog": cog, "sog_kn": sog_kn,
            "name": name_val or mmsi,
            "ship_type": ship_type,
            "loa_m": loa_m,
            "nav_status": nav_status,
            "ais_class": ais_class,
            "category": category,
        }

    def _own_category(self, own: dict) -> str:
        return own.get("category", "power")

    def _classify_tier(self, cpa: float, tcpa_min: float, loa_m: float | None,
                       rng: float, tgt_cog: float, own: dict, mmsi: str) -> str | None:
        if self.mode == "waterway":
            return self._classify_tier_waterway(cpa, tcpa_min, loa_m, rng, tgt_cog, own, mmsi)
        return self._classify_tier_open_water(cpa, tcpa_min, loa_m)

    def _classify_tier_open_water(self, cpa: float, tcpa_min: float, loa_m: float | None) -> str | None:
        if cpa < self.ow_urgent_cpa and tcpa_min < self.ow_urgent_tcpa:
            return "URGENT"

        if loa_m is not None and loa_m >= self.ow_headsup_large_loa:
            if cpa < self.ow_headsup_large_cpa and tcpa_min < self.ow_headsup_large_tcpa:
                return "HEADS-UP"

        if cpa < self.ow_headsup_small_cpa and tcpa_min < self.ow_headsup_small_tcpa:
            return "HEADS-UP"

        return None

    def _classify_tier_waterway(self, cpa: float, tcpa_min: float, loa_m: float | None,
                                rng: float, tgt_cog: float, own: dict, mmsi: str) -> str | None:
        if cpa < self.ww_urgent_cpa and tcpa_min < self.ww_urgent_tcpa:
            return "URGENT"

        if (loa_m is not None and loa_m >= self.ww_overtake_loa
                and cpa < self.ww_overtake_cpa):
            return "HEADS-UP"

        return None

    def _should_alert(self, t: _Target, tier: str, cpa: float, now: float) -> bool:
        if not t.last_alert_tier:
            return True

        if tier == "URGENT" and t.last_alert_tier == "HEADS-UP":
            return True

        if t.last_alert_cpa is not None and cpa < t.last_alert_cpa - self.realert_cpa_worsen:
            return True

        if now - t.last_alert_time >= self.realert_cooldown:
            return True

        return False

    def _build_alert(self, tier: str, tgt: dict, own: dict, rng: float,
                     cpa: float, tcpa_min: float, rel_bearing: float,
                     true_bearing: float, encounter: dict) -> dict:
        bearing_txt = _bearing_text(rel_bearing)
        aspect_txt = _aspect_text(_relative_bearing(tgt["cog"], _normalize_angle(true_bearing + 180)))
        name = tgt["name"]
        ais_class = tgt.get("ais_class") or "?"
        loa_str = f", LOA {tgt['loa_m']:.0f}m" if tgt.get("loa_m") else ""
        type_str = f" ({tgt['nav_status']})" if tgt.get("nav_status") else ""

        caveat = ""
        if tgt["category"] == "sport_fishing":
            caveat = " [Broadcasting 'fishing' — likely recreational, not commercial (Rule 3(d))]"

        action_lines = []
        safe_cpa = self.ow_urgent_cpa if self.mode == "open_water" else self.ww_urgent_cpa
        if tier == "URGENT":
            action_lines.append(f"Hail {name} on Ch 16 AND alter course now")
            turn = _suggested_turn(own["cog"], own["sog_kn"], tgt["lat"], tgt["lon"],
                                   tgt["cog"], tgt["sog_kn"], own["lat"], own["lon"],
                                   max(safe_cpa * 2, 0.5))
            if turn:
                action_lines.append(f"Suggest {turn}° to starboard")
        elif encounter.get("give_way") == "own":
            action_lines.append(f"Hail {name} on Ch 16 or Ch 13 to agree passing arrangement")
            turn = _suggested_turn(own["cog"], own["sog_kn"], tgt["lat"], tgt["lon"],
                                   tgt["cog"], tgt["sog_kn"], own["lat"], own["lon"],
                                   max(safe_cpa * 2, 0.5))
            if turn:
                action_lines.append(f"Alter course {turn}° to starboard")
        elif encounter.get("give_way") == "both":
            action_lines.append(f"Hail {name} on Ch 16 — both alter to starboard (Rule 14)")
        else:
            action_lines.append("Maintain course and speed — monitor")
            if tcpa_min < 5:
                action_lines.append(f"Give-way vessel not acting — consider avoiding action (Rule 17(b))")

        action_text = ". ".join(action_lines)
        own_status = "power-driven" if own.get("category", "power") in ("power", "sport_fishing") else "under sail"

        summary = (f"{name} {bearing_txt}, {rng:.1f} nm, CPA {cpa:.2f} nm in {tcpa_min:.0f} min — "
                   f"{encounter['encounter']}")
        detail = (
            f"{tier} — {name} (Class {ais_class}{loa_str}){type_str}{caveat}\n"
            f"Range {rng:.1f} nm, {bearing_txt} ({aspect_txt}), "
            f"COG {tgt['cog']:.0f}°, SOG {tgt['sog_kn']:.1f} kn\n"
            f"CPA {cpa:.2f} nm, TCPA {tcpa_min:.0f} min\n"
            f"We are {own_status}. {encounter['description']}\n"
            f"Action: {action_text}"
        )

        data = {
            "mmsi": tgt.get("mmsi", tgt["name"]),
            "name": name,
            "tier": tier,
            "range_nm": round(rng, 2),
            "cpa_nm": round(cpa, 2),
            "tcpa_min": round(tcpa_min, 1),
            "bearing": round(true_bearing, 1),
            "rel_bearing": round(rel_bearing, 1),
            "target_cog": round(tgt["cog"], 1),
            "target_sog_kn": round(tgt["sog_kn"], 1),
            "encounter": encounter["encounter"],
            "rule": encounter["rule"],
            "give_way": encounter["give_way"],
            "own_status": own_status,
            "mode": self.mode,
            "detail": detail,
        }

        return {"summary": summary, "data": data}

    def _expire_targets(self, now: float) -> None:
        gone = []
        for mmsi, t in self._targets.items():
            if t.gone_since == 0:
                t.gone_since = now
            elif now - t.gone_since > self.realert_cooldown:
                gone.append(mmsi)
        for mmsi in gone:
            del self._targets[mmsi]
