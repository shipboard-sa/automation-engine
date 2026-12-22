"""
Purpose: Record nearby anchored or moored vessels from AIS.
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

log = logging.getLogger("engine.ais_vessel_watch")

SOURCE = "ais-vessel-watch"
NM_PER_DEG_LAT = 60.0
M_TO_FT = 3.28084
DEFAULT_SCAN_INTERVAL_S = 300.0
DEFAULT_RADIUS_NM = 0.5
DEFAULT_ENCOUNTER_COOLDOWN_S = 86400.0
DEFAULT_STALE_POSITION_S = 180.0

SAILING_VESSEL = 36
PLEASURE_CRAFT = 37
DEFAULT_SHIP_TYPES = [SAILING_VESSEL, PLEASURE_CRAFT]
DEFAULT_NAV_STATUSES = ["anchored", "moored"]

_SHIP_TYPE_LABELS: dict[int, str] = {
    36: "Sailing",
    37: "Pleasure Craft",
}

HttpFn = Callable[[str, str, dict | None], tuple[int, Any]]


def _distance_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    cos_lat = math.cos(math.radians((lat1 + lat2) / 2))
    dx = (lon2 - lon1) * NM_PER_DEG_LAT * cos_lat
    dy = (lat2 - lat1) * NM_PER_DEG_LAT
    return math.hypot(dx, dy)


def _extract_mmsi(vessel_key: str) -> str | None:
    if vessel_key == "self":
        return None
    if vessel_key.startswith("urn:mrn:imo:mmsi:"):
        mmsi = vessel_key.split(":")[-1]
        return mmsi if mmsi.isdigit() else None
    if vessel_key.startswith("urn:mrn:signalk:"):
        return None
    return vessel_key if vessel_key.isdigit() else None


class AisVesselWatch:

    def __init__(self, cfg: dict | None, wall: Callable[[], float] | None = None,
                 http_fn: HttpFn | None = None):
        cfg = cfg or {}
        self.enabled: bool = cfg.get("enabled", True)
        self.dry_run: bool = cfg.get("dry_run", True)
        self.scan_interval_s: float = float(cfg.get("scan_interval_s", DEFAULT_SCAN_INTERVAL_S))
        self.radius_nm: float = float(cfg.get("radius_nm", DEFAULT_RADIUS_NM))
        self.encounter_cooldown_s: float = float(cfg.get("encounter_cooldown_s",
                                                          DEFAULT_ENCOUNTER_COOLDOWN_S))
        self.stale_position_s: float = float(cfg.get("stale_position_s", DEFAULT_STALE_POSITION_S))
        self.ship_types: set[int] = set(int(t) for t in cfg.get("ship_types", DEFAULT_SHIP_TYPES))
        self.nav_statuses: set[str] = set(
            s.lower().strip() for s in cfg.get("nav_statuses", DEFAULT_NAV_STATUSES)
        )

        sk = cfg.get("signalk") or {}
        self.signalk_base: str = sk.get("url", "http://127.0.0.1:3000").rstrip("/")
        token_env = sk.get("token_env", "SIGNALK_TOKEN")
        self._sk_token: str | None = os.environ.get(token_env) if token_env else None

        mx = cfg.get("mxinv") or {}
        self.mxinv_url: str = mx.get("url", "http://localhost:8000").rstrip("/")
        mx_token_env = mx.get("token_env", "MXINV_EVENTS_TOKEN")
        self._mx_token: str | None = os.environ.get(mx_token_env) if mx_token_env else None

        self._wall = wall or time.time
        self._http_fn = http_fn
        self._last_scan: float = 0.0
        self._seen: dict[str, float] = {}
        self._events: list[tuple[str, dict, str]] = []
        self._sk_error_count: int = 0
        self._own_mmsi: str | None = None
        self._stats: dict[str, int] = {
            "scans": 0, "vessels_pushed": 0, "encounters_pushed": 0, "skipped_seen": 0,
        }


    def tick(self, table: Any, now: float, boat_mode: str | None = None) -> dict:
        if not self.enabled:
            return {}
        if now - self._last_scan < self.scan_interval_s:
            return {}
        self._last_scan = now

        pos_r = table.read("sk.position", now)
        if not pos_r.known:
            return {}
        fix = pos_r.value
        if not isinstance(fix, dict):
            return {}
        own_lat = fix.get("latitude")
        own_lon = fix.get("longitude")
        if not isinstance(own_lat, (int, float)) or not isinstance(own_lon, (int, float)):
            return {}

        vessels = self._fetch_vessels()
        if vessels is None:
            return {}

        self._stats["scans"] += 1
        wall_now = self._wall()

        for vessel_key, vdata in vessels.items():
            mmsi = _extract_mmsi(vessel_key)
            if mmsi is None:
                continue
            if self._own_mmsi and mmsi == self._own_mmsi:
                continue
            self._evaluate_target(mmsi, vdata, own_lat, own_lon, now, wall_now)

        return {}

    def drain(self) -> list[tuple[str, dict, str]]:
        out, self._events = self._events, []
        return out

    def view(self) -> dict:
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "radius_nm": self.radius_nm,
            "tracked_vessels": len(self._seen),
            "stats": dict(self._stats),
            "sk_errors": self._sk_error_count,
        }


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
                log.info("ais_vessel_watch: SignalK connection restored")
            self._sk_error_count = 0
            if isinstance(data, dict):
                self_data = data.get("self")
                if self._own_mmsi is None and isinstance(self_data, dict):
                    mmsi_val = self_data.get("mmsi")
                    if mmsi_val:
                        self._own_mmsi = str(mmsi_val)
                return data
            return None
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
            self._sk_error_count += 1
            if self._sk_error_count <= 3:
                log.warning("ais_vessel_watch: SignalK fetch failed: %s", exc)
            return None


    def _parse_target(self, mmsi: str, vdata: dict) -> dict | None:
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
                pos_time = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                age_s = (datetime.now(timezone.utc) - pos_time).total_seconds()
                if age_s > self.stale_position_s:
                    return None
            except (ValueError, TypeError):
                pass

        nav_state_obj = nav.get("state") or {}
        nav_status = nav_state_obj.get("value") if isinstance(nav_state_obj, dict) else None
        if isinstance(nav_status, str):
            nav_status = nav_status.lower().strip()
        else:
            nav_status = None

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

        name_val = vdata.get("name") or ""
        if isinstance(name_val, dict):
            name_val = name_val.get("value", "")
        name = str(name_val).strip() if name_val else ""

        length = design.get("length") or {}
        loa_obj = length.get("overall") if isinstance(length, dict) else None
        loa_m: float | None = None
        if isinstance(loa_obj, dict):
            loa_m = loa_obj.get("value")
        elif isinstance(loa_obj, (int, float)):
            loa_m = loa_obj
        if loa_m is not None and not isinstance(loa_m, (int, float)):
            loa_m = None

        beam_obj = design.get("beam") or {}
        beam_m: float | None = None
        if isinstance(beam_obj, dict):
            beam_m = beam_obj.get("value")
        elif isinstance(beam_obj, (int, float)):
            beam_m = beam_obj
        if beam_m is not None and not isinstance(beam_m, (int, float)):
            beam_m = None

        comm = vdata.get("communication") or {}
        cs_obj = comm.get("callsignVhf") or {}
        call_sign = cs_obj.get("value") if isinstance(cs_obj, dict) else None
        if isinstance(call_sign, str):
            call_sign = call_sign.strip() or None
        else:
            call_sign = None

        flag_obj = vdata.get("flag") or {}
        flag = flag_obj.get("value") if isinstance(flag_obj, dict) else None
        if isinstance(flag, str):
            flag = flag.strip() or None
        else:
            flag = None

        return {
            "lat": lat, "lon": lon,
            "name": name or mmsi,
            "ship_type": ship_type,
            "nav_status": nav_status,
            "loa_m": loa_m,
            "beam_m": beam_m,
            "call_sign": call_sign,
            "flag": flag,
        }

    def _evaluate_target(self, mmsi: str, vdata: dict, own_lat: float, own_lon: float,
                         now: float, wall_now: float) -> None:
        tgt = self._parse_target(mmsi, vdata)
        if tgt is None:
            return
        if tgt["ship_type"] not in self.ship_types:
            return
        if tgt["nav_status"] is not None and tgt["nav_status"] not in self.nav_statuses:
            return

        dist = _distance_nm(own_lat, own_lon, tgt["lat"], tgt["lon"])
        if dist > self.radius_nm:
            return

        last_push = self._seen.get(mmsi, 0.0)
        if wall_now - last_push < self.encounter_cooldown_s:
            self._stats["skipped_seen"] += 1
            return

        self._seen[mmsi] = wall_now

        label = "DRY RUN " if self.dry_run else ""
        type_label = _SHIP_TYPE_LABELS.get(tgt["ship_type"], f"type {tgt['ship_type']}")
        self._events.append((
            f"AIS vessel watch {label}push: {tgt['name']} (MMSI {mmsi}, {type_label}) "
            f"at {dist:.2f} nm — {tgt['nav_status']}",
            {"mmsi": mmsi, "name": tgt["name"], "ship_type": tgt["ship_type"],
             "nav_status": tgt["nav_status"], "distance_nm": round(dist, 2),
             "dry_run": self.dry_run},
            "LOG",
        ))
        self._stats["vessels_pushed"] += 1
        log.info("ais_vessel_watch %spush: %s (MMSI %s, %s, %.2f nm, %s)",
                 label, tgt["name"], mmsi, type_label, dist, tgt["nav_status"])

        if self.dry_run:
            return

        self._push_async(mmsi, tgt, own_lat, own_lon, wall_now)


    def _push_async(self, mmsi: str, tgt: dict, own_lat: float, own_lon: float,
                    wall_now: float) -> None:
        def _do() -> None:
            try:
                vessel_id = self._create_or_find_vessel(mmsi, tgt)
                if vessel_id is None:
                    log.warning("ais_vessel_watch: could not create/find vessel MMSI %s", mmsi)
                    return
                self._create_encounter(vessel_id, own_lat, own_lon, wall_now)
                self._stats["encounters_pushed"] += 1
            except Exception as exc:
                log.warning("ais_vessel_watch: push failed for MMSI %s: %s", mmsi, exc)

        if self._http_fn:
            _do()
        else:
            threading.Thread(target=_do, daemon=True).start()

    def _create_or_find_vessel(self, mmsi: str, tgt: dict) -> int | None:
        body: dict[str, Any] = {
            "vessel_name": tgt["name"],
            "mmsi": mmsi,
            "vessel_type": _SHIP_TYPE_LABELS.get(tgt["ship_type"]),
            "notes": "Added by AIS vessel watch",
        }
        if tgt.get("call_sign"):
            body["call_sign"] = tgt["call_sign"]
        if tgt.get("flag"):
            body["flag"] = tgt["flag"]
        if tgt.get("loa_m") is not None:
            body["loa_ft"] = round(tgt["loa_m"] * M_TO_FT, 1)
        if tgt.get("beam_m") is not None:
            body["beam_ft"] = round(tgt["beam_m"] * M_TO_FT, 1)

        status, resp = self._mx_post("/api/vessels", body)
        if 200 <= status < 300 and isinstance(resp, dict):
            vid = resp.get("vessel_id")
            if isinstance(vid, int):
                log.info("ais_vessel_watch: created vessel %d for MMSI %s", vid, mmsi)
                return vid

        if status == 400:
            return self._find_vessel_by_mmsi(mmsi)

        log.warning("ais_vessel_watch: create vessel MMSI %s returned %d", mmsi, status)
        return None

    def _find_vessel_by_mmsi(self, mmsi: str) -> int | None:
        path = f"/api/vessels?search={urllib.parse.quote(mmsi)}"
        status, resp = self._mx_get(path)
        if status == 200 and isinstance(resp, list):
            for v in resp:
                if str(v.get("mmsi", "")).strip() == mmsi:
                    vid = v.get("vessel_id")
                    if isinstance(vid, int):
                        return vid
        return None

    def _create_encounter(self, vessel_id: int, own_lat: float, own_lon: float,
                          wall_now: float) -> None:
        ts = datetime.fromtimestamp(wall_now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {
            "encountered_at": ts,
            "latitude": round(own_lat, 6),
            "longitude": round(own_lon, 6),
            "source": "ais",
        }
        status, _ = self._mx_post(f"/api/vessels/{vessel_id}/encounters", body)
        if 200 <= status < 300:
            log.info("ais_vessel_watch: encounter logged for vessel %d", vessel_id)
        else:
            log.warning("ais_vessel_watch: encounter POST for vessel %d returned %d",
                        vessel_id, status)


    def _mx_post(self, path: str, body: dict) -> tuple[int, Any]:
        if self._http_fn:
            return self._http_fn("POST", path, body)
        url = self.mxinv_url + path
        data = json.dumps(body).encode()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._mx_token:
            headers["Authorization"] = f"Bearer {self._mx_token}"
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        return self._do_mx_request(req)

    def _mx_get(self, path: str) -> tuple[int, Any]:
        if self._http_fn:
            return self._http_fn("GET", path, None)
        url = self.mxinv_url + path
        headers: dict[str, str] = {}
        if self._mx_token:
            headers["Authorization"] = f"Bearer {self._mx_token}"
        req = urllib.request.Request(url, method="GET", headers=headers)
        return self._do_mx_request(req)

    @staticmethod
    def _do_mx_request(req: urllib.request.Request) -> tuple[int, Any]:
        try:
            with urllib.request.urlopen(req, timeout=10.0) as r:
                raw = r.read()
                resp = json.loads(raw) if raw else None
                return r.status, resp
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            resp = None
            try:
                resp = json.loads(raw) if raw else None
            except (json.JSONDecodeError, ValueError):
                pass
            return exc.code, resp
        except (urllib.error.URLError, OSError) as exc:
            log.warning("ais_vessel_watch: mx-inv unreachable: %s", exc)
            return 0, None
