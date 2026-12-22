"""
Purpose: Distance from a position to the nearest coastline (needs a GeoJSON file you supply).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

_NM_PER_DEG_LAT = 60.0

_DEFAULT_DATA = Path(__file__).resolve().parent.parent.parent / "data" / "coastline.geojson"

_BOUNDS = {"lon_min": -180.0, "lat_min": -90.0, "lon_max": 180.0, "lat_max": 90.0}

Segment = list[tuple[float, float]]

_cache: tuple[str, list[Segment]] | None = None


def _load(path: str) -> list[Segment]:
    global _cache
    if _cache is not None and _cache[0] == path:
        return _cache[1]
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    segs: list[Segment] = []
    for feat in data.get("features", ()):
        geom = feat.get("geometry", {})
        if geom.get("type") != "LineString":
            continue
        coords = geom.get("coordinates", [])
        if len(coords) >= 2:
            segs.append([(float(lon), float(lat)) for lon, lat in coords])
    _cache = (path, segs)
    return segs


def _nearest_on_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    if dx == 0.0 and dy == 0.0:
        ex, ey = px - ax, py - ay
        return ex * ex + ey * ey
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    nx, ny = ax + t * dx - px, ay + t * dy - py
    return nx * nx + ny * ny


class CoastDataUnavailable(Exception):
    pass


def coast_distance_nm(lat: float, lon: float, *, data_path: str | Path | None = None) -> float | None:
    b = _BOUNDS
    if not (b["lon_min"] <= lon <= b["lon_max"] and b["lat_min"] <= lat <= b["lat_max"]):
        return None
    path = str(data_path or _DEFAULT_DATA)
    try:
        segments = _load(path)
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise CoastDataUnavailable(f"coastline data not loadable: {path}: {e}") from e
    if not segments:
        raise CoastDataUnavailable(f"coastline data has no usable segments: {path}")

    cos_lat = math.cos(math.radians(lat))
    lon_scale = _NM_PER_DEG_LAT * cos_lat

    best_sq = float("inf")
    for seg in segments:
        for i in range(len(seg) - 1):
            s_lon1, s_lat1 = seg[i]
            s_lon2, s_lat2 = seg[i + 1]
            ax = (s_lon1 - lon) * lon_scale
            ay = (s_lat1 - lat) * _NM_PER_DEG_LAT
            bx = (s_lon2 - lon) * lon_scale
            by = (s_lat2 - lat) * _NM_PER_DEG_LAT
            d_sq = _nearest_on_segment(0.0, 0.0, ax, ay, bx, by)
            if d_sq < best_sq:
                best_sq = d_sq
    return math.sqrt(best_sq)


def distance_to_coast_nm(lat: float, lon: float, *, data_path: str | Path | None = None) -> float | None:
    try:
        return coast_distance_nm(lat, lon, data_path=data_path)
    except CoastDataUnavailable:
        return None
