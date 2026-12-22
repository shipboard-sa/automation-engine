"""
Purpose: Check an anchorage against a restricted-area data file (advice only).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import logging
import math
import time
from array import array
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..signals import SignalTable

log = logging.getLogger("engine.anchor_zone")

SCHEMA = 1
KIND = "anchor_zones"
M_PER_DEG_LAT = 111_120.0
TIER_BANNED, TIER_CHECK, TIER_NEAR = 1, 2, 3
ARMED_STATES = ("ACQUIRING", "LOCKED", "CONSERVATIVE", "ALARM")
STALE_DAYS = 60
NO_DATA_NOTE = "No restriction data here - not a clearance."
_DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"


class ZoneDataUnavailable(Exception):
    pass


_cache: dict[str, tuple[tuple[int, int], tuple[dict, list[dict]]]] = {}


def load_zones(path: Path) -> tuple[dict, list[dict]]:
    try:
        st = path.stat()
    except OSError as e:
        raise ZoneDataUnavailable(f"anchor zone data not loadable: {path}: {e}") from e
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(str(path))
    if hit is None or hit[0] != stamp:
        hit = _cache[str(path)] = (stamp, _read_zones(path))
    return hit[1]


def _read_zones(path: Path) -> tuple[dict, list[dict]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("schema") != SCHEMA or doc.get("kind") != KIND:
            raise ValueError(f"not a schema-{SCHEMA} {KIND} file")
        sites = []
        for s in doc["sites"]:
            parts = []
            for p in s["parts"]:
                w, so, e, n = (float(v) for v in p["b"])
                rings = [array("d", (float(v) for pt in ring for v in pt[:2])) for ring in p["r"]]
                parts.append((w, so, e, n, rings))
            tier = int(s["tier"])
            if tier not in (TIER_BANNED, TIER_CHECK):
                raise ValueError(f"site {s.get('id')}: tier {tier}")
            sites.append({"id": str(s["id"]), "name": str(s.get("name", "")),
                          "authority": str(s.get("authority", "")), "tier": tier,
                          "designation": str(s.get("designation", "")), "reason": str(s.get("reason", "")),
                          "confidence": str(s.get("confidence", "")), "from": str(s.get("from", "")),
                          "to": str(s.get("to", "")), "note": str(s.get("note", "")),
                          "url": str(s.get("url", "")), "parts": parts})
        dataset = dict(doc["dataset"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise ZoneDataUnavailable(f"anchor zone data not loadable: {path}: {e}") from e
    if not sites:
        raise ZoneDataUnavailable(f"anchor zone data holds no zones: {path}")
    return dataset, sites


def window_active(start: str, end: str, month: int, day: int) -> bool:
    if not start or not end:
        return True
    try:
        f = (int(start[:2]), int(start[3:5]))
        t = (int(end[:2]), int(end[3:5]))
    except (ValueError, IndexError):
        return True
    today = (month, day)
    return f <= today <= t if f <= t else (today >= f or today <= t)


def probe_part(rings: list, lat: float, lon: float, kx: float) -> tuple[bool, float]:
    inside = False
    best = float("inf")
    for ring in rings:
        n = len(ring)
        if n < 6:
            continue
        ax = (ring[n - 2] - lon) * kx
        ay = (ring[n - 1] - lat) * M_PER_DEG_LAT
        for i in range(0, n, 2):
            bx = (ring[i] - lon) * kx
            by = (ring[i + 1] - lat) * M_PER_DEG_LAT
            if (ay > 0.0) != (by > 0.0) and ax + (bx - ax) * (-ay / (by - ay)) > 0.0:
                inside = not inside
            dx, dy = bx - ax, by - ay
            d = dx * dx + dy * dy
            t = 0.0 if d == 0.0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / d))
            px, py = ax + t * dx, ay + t * dy
            q = px * px + py * py
            if q < best:
                best = q
            ax, ay = bx, by
    return inside, (0.0 if inside else math.sqrt(best))


def evaluate(sites: list[dict], lat: float, lon: float, radius_m: float, near_m: float,
             month: int, day: int) -> list[dict]:
    kx = M_PER_DEG_LAT * max(math.cos(math.radians(lat)), 0.01)
    reach = radius_m + near_m
    pad_lat, pad_lon = reach / M_PER_DEG_LAT, reach / kx
    hits: list[dict] = []
    for s in sites:
        if not window_active(s["from"], s["to"], month, day):
            continue
        inside, dist = False, float("inf")
        for w, so, e, n, rings in s["parts"]:
            if lon < w - pad_lon or lon > e + pad_lon or lat < so - pad_lat or lat > n + pad_lat:
                continue
            i, d = probe_part(rings, lat, lon, kx)
            inside, dist = inside or i, min(dist, d)
            if inside:
                break
        if not inside and dist > reach:
            continue
        relation = "inside" if inside else "overlaps" if dist <= radius_m else "near"
        hits.append({k: s[k] for k in ("id", "name", "authority", "designation", "reason", "confidence",
                                       "note", "url")}
                    | {"zone_tier": s["tier"], "tier": TIER_NEAR if relation == "near" else s["tier"],
                       "relation": relation, "distance_m": 0.0 if inside else round(dist, 1)})
    order = {"inside": 0, "overlaps": 1, "near": 2}
    hits.sort(key=lambda h: (h["tier"], order[h["relation"]], h["distance_m"], h["name"], h["id"]))
    return hits


def alert_text(hits: list[dict], radius_m: float, radius_source: str, license_: str) -> str:
    live = [h for h in hits if h["tier"] in (TIER_BANNED, TIER_CHECK)]
    if not live:
        return ""
    top = live[0]
    where = "you are inside" if top["relation"] == "inside" else "your swing circle reaches"
    name = top["name"] + (f" ({top['authority']})" if top["authority"] else "")
    if top["tier"] == TIER_BANNED:
        head = f"Anchoring prohibited here: {where} {name}."
    else:
        head = (f"Anchoring restricted or unverified: {where} {name} - {top['reason']} in the dataset. "
                "Check with the authority before staying.")
    more = f" +{len(live) - 1} more zone(s)." if len(live) > 1 else ""
    note = f" \"{top['note']}\"" if top["note"] else ""
    source = "anchor box circle" if radius_source == "box" else "assumed"
    return (f"{head}{note}{more} Swing circle {radius_m:.0f} m ({source}). "
            f"Advisory - verify. (ProtectedSeas Navigator, {license_})")


def parse_box(value: Any) -> tuple[str, float | None]:
    if not isinstance(value, str):
        return "", None
    state, _, radius = value.partition(":")
    try:
        r = float(radius) if radius else None
    except ValueError:
        r = None
    return state, r if r and r > 0 else None


class AnchorZoneWatch:

    def __init__(self, cfg: dict | None, wall: Callable[[], float] | None = None):
        self.enabled = cfg is not None
        cfg = cfg or {}
        self.position_signal: str = cfg.get("position", "sk.position")
        self.box_signal: str = cfg.get("box", "net.anchor_watch")
        path = Path(cfg.get("file", "anchor_zones.json"))
        self.path = path if path.is_absolute() else _DATA_DIR / path
        self.modes: tuple[str, ...] = tuple(cfg.get("modes", ["ANCHOR"]))
        self.default_radius_m = float(cfg.get("default_radius_m", 60.0))
        self.near_m = float(cfg.get("near_m", 100.0))
        self.move_m = float(cfg.get("move_m", 100.0))
        self.radius_change_m = float(cfg.get("radius_change_m", 5.0))
        self.rearm_s = float(cfg.get("rearm_s", 3.0))
        self.period = float(cfg.get("period", 2.0))
        self._wall = wall or time.time

        self.dataset: dict = {}
        self.sites: list[dict] | None = None
        self.data_error = ""
        if self.enabled:
            try:
                self.dataset, self.sites = load_zones(self.path)
                log.info("anchor zones: %d zones, dataset %s", len(self.sites), self.dataset.get("dataset_date"))
            except ZoneDataUnavailable as e:
                self.data_error = str(e)
                log.error("%s", e)
        self._events: list[tuple[str, dict]] = []
        self._reported_missing = False
        self._last_tick: float | None = None
        self._reset()

    def _reset(self) -> None:
        self.active = False
        self.tier = 0
        self.text = ""
        self.hits: list[dict] = []
        self.radius_m = self.default_radius_m
        self.radius_source = "assumed"
        self.at: tuple[float, float] | None = None
        self.day: date | None = None
        self.position_ok = True
        self.box_state = ""
        self._raised: set[str] = set()
        self._rearm_until: float | None = None

    def tick(self, table: SignalTable, mode: str | None, now: float) -> dict[str, Any]:
        if not self.enabled:
            return {}
        if self._last_tick is not None and now - self._last_tick < self.period:
            return self._signals(now)
        self._last_tick = now

        box = table.read(self.box_signal, now)
        state, box_radius = parse_box(box.value) if box.known else ("", None)
        if not (mode in self.modes or state in ARMED_STATES):
            if self.active and not box.known and mode is None:
                return self._signals(now)
            if self.active:
                self._reset()
            self.box_state = state
            return self._signals(now)
        self.active = True
        self.box_state = state

        if self.sites is None:
            if not self._reported_missing:
                self._reported_missing = True
                self._events.append((f"Anchor zone check unavailable: {self.data_error}", {"data_missing": True}))
            return self._signals(now)

        fix = table.read(self.position_signal, now)
        value = fix.value if fix.known else None
        lat = value.get("latitude") if isinstance(value, dict) else None
        lon = value.get("longitude") if isinstance(value, dict) else None
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            self.position_ok = False
            return self._signals(now)
        self.position_ok = True

        if box_radius is not None:
            radius, source = box_radius, "box"
        elif self.radius_source == "box" and state != "OFF":
            radius, source = self.radius_m, "box"
        else:
            radius, source = self.default_radius_m, "assumed"

        if (self.at is None or self._today() != self.day or self._moved_m(lat, lon) > self.move_m
                or abs(radius - self.radius_m) > self.radius_change_m):
            self._evaluate(float(lat), float(lon), radius, source, now)
        return self._signals(now)

    def _moved_m(self, lat: float, lon: float) -> float:
        assert self.at is not None
        dy = (lat - self.at[0]) * M_PER_DEG_LAT
        dx = (lon - self.at[1]) * M_PER_DEG_LAT * math.cos(math.radians(lat))
        return math.hypot(dx, dy)

    def _today(self) -> date:
        return datetime.fromtimestamp(self._wall(), tz=timezone.utc).date()

    def _evaluate(self, lat: float, lon: float, radius: float, source: str, now: float) -> None:
        assert self.sites is not None
        first = self.at is None
        was_tier = self.tier
        self.at, self.radius_m, self.radius_source = (lat, lon), radius, source
        today = self.day = self._today()
        self.hits = evaluate(self.sites, lat, lon, radius, self.near_m, today.month, today.day)
        live = [h for h in self.hits if h["tier"] in (TIER_BANNED, TIER_CHECK)]
        self.tier = live[0]["tier"] if live else (TIER_NEAR if self.hits else 0)
        self.text = alert_text(self.hits, radius, source, str(self.dataset.get("license", "CC BY 4.0")))
        ids = {h["id"] for h in live}
        if ids - self._raised and self.tier == was_tier and self.tier in (TIER_BANNED, TIER_CHECK):
            self._rearm_until = now + self.rearm_s
        changed = first or ids != self._raised or self.tier != was_tier
        self._raised = ids
        if changed:
            self._events.append((self.summary(), {"lat": round(lat, 5), "lon": round(lon, 5), "radius_m": radius,
                                                  "radius_source": source, "tier": self.tier,
                                                  "zones": [h["id"] for h in self.hits]}))

    def summary(self) -> str:
        if self.text:
            return f"Anchor zone check: {self.text}"
        if self.hits:
            top = self.hits[0]
            return (f"Anchor zone check: swing circle within {self.near_m:.0f} m of {top['name']} "
                    f"({top['distance_m']:.0f} m)")
        return f"Anchor zone check: {NO_DATA_NOTE}"

    def _signals(self, now: float) -> dict[str, Any]:
        tier = self.tier
        if self._rearm_until is not None:
            if now < self._rearm_until:
                tier = 0
            else:
                self._rearm_until = None
        return {"anchorzone.active": self.active, "anchorzone.tier": tier, "anchorzone.text": self.text,
                "anchorzone.data_ok": self.sites is not None}

    def view(self) -> dict[str, Any]:
        age = None
        try:
            age = (self._today() - date.fromisoformat(self.dataset["dataset_date"])).days
        except (KeyError, ValueError, TypeError):
            pass
        return {"enabled": self.enabled, "active": self.active, "data_ok": self.sites is not None,
                "data_error": self.data_error, "position_ok": self.position_ok,
                "position": None if self.at is None else {"lat": self.at[0], "lon": self.at[1]},
                "radius_m": self.radius_m, "radius_source": self.radius_source, "box_state": self.box_state,
                "tier": self.tier, "text": self.text, "zones": self.hits,
                "note": NO_DATA_NOTE if self.active and not self.hits else "",
                "dataset": self.dataset or None, "age_days": age,
                "stale": age is not None and age > STALE_DAYS}

    def drain(self) -> list[tuple[str, dict]]:
        out, self._events = self._events, []
        return out
