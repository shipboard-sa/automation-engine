"""
Purpose: Offshore / inshore detection from coast distance.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from ..adapters.adguard import OffshoreThrottle
from ..signals import SignalTable
from .coastal import CoastDataUnavailable, coast_distance_nm

log = logging.getLogger("engine.offshore")

SOURCE = "engine:offshore"
DEFAULT_PERIOD = 60.0
DEFAULT_LIMIT_NM = 12.0
DEFAULT_HYSTERESIS_NM = 2.0
DEFAULT_RECONCILE_PERIOD = 300.0


class OffshoreWatch:

    def __init__(self, cfg: dict | None,
                 wall: Callable[[], str] | None = None):
        cfg = cfg or {}
        self.position_signal: str = cfg.get("position", "sk.position")
        self.active_signal: str = cfg.get("active_signal", "offshore.active")
        self.coast_signal: str = cfg.get("coast_signal", "offshore.coast_nm")
        self.limit_nm: float = float(cfg.get("limit_nm", DEFAULT_LIMIT_NM))
        self.hysteresis_nm: float = float(cfg.get("hysteresis_nm", DEFAULT_HYSTERESIS_NM))
        self.period: float = float(cfg.get("period", DEFAULT_PERIOD))
        self.coastline_path: str | None = cfg.get("coastline_path")
        self.dry_run: bool = cfg.get("dry_run", True)
        self.fault_signal: str = cfg.get("fault_signal", "offshore.throttle_fault")
        self.reconcile_period: float = float(cfg.get("reconcile_period", DEFAULT_RECONCILE_PERIOD))

        self.throttle = OffshoreThrottle(cfg.get("throttle"))

        self._offshore: bool = False
        self._last_compute: float = 0.0
        self._last_coast_nm: float | None = None
        self._events: list[tuple[str, dict]] = []
        self._ev_lock = threading.Lock()
        self._last_reconcile: float = 0.0
        self._fault_reported: bool = False
        self._wall = wall
        self.dish_state_signal: str = cfg.get("dish_state_signal", "starlink.state")
        self.ocean_states: set[str] = set(cfg.get("ocean_states", ["IN_OCEAN"]))
        self._gps_off: bool = False
        self._gps_ok: bool = False
        self._dish_ocean: bool = False
        self._last_fix: tuple[float, float] | None = None
        self._data_missing: bool = False

    def tick(self, table: SignalTable, now: float) -> dict[str, Any]:
        if now - self._last_compute < self.period:
            return self._current_signals()

        self._last_compute = now
        self._gps_ok = False
        self._tick_gps(table, now)
        self._combine(table, now)
        return self._current_signals()

    def _dish_ocean_now(self, table: SignalTable, now: float) -> bool:
        if not self.ocean_states:
            return False
        try:
            r = table.read(self.dish_state_signal, now)
        except KeyError:
            return self._dish_ocean
        if r.known and isinstance(r.value, str):
            self._dish_ocean = r.value in self.ocean_states
        return self._dish_ocean

    def _combine(self, table: SignalTable, now: float) -> None:
        dish = self._dish_ocean_now(table, now)
        want = self._gps_off or dish
        if want != self._offshore:
            if dish and not self._gps_off:
                why = f"Starlink dish reports {self.dish_state_signal}={'/'.join(sorted(self.ocean_states))}"
            else:
                why = None
            lat, lon = self._last_fix if self._last_fix else (0.0, 0.0)
            self._transition(want, lat, lon, self._last_coast_nm, why)
        if self._gps_ok or dish:
            self._maybe_reconcile(now)

    def _tick_gps(self, table: SignalTable, now: float) -> None:
        r = table.read(self.position_signal, now)
        if not r.known:
            return
        fix = r.value
        if not isinstance(fix, dict):
            return
        lat = fix.get("latitude")
        lon = fix.get("longitude")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return

        kwargs = {}
        if self.coastline_path:
            kwargs["data_path"] = self.coastline_path

        try:
            coast_nm = coast_distance_nm(lat, lon, **kwargs)
        except CoastDataUnavailable as e:
            if not self._data_missing:
                self._data_missing = True
                log.error("offshore: %s - holding state (offshore=%s)", e, self._offshore)
                self._events.append((f"Offshore watch: coastline data unavailable ({e}); holding state",
                                     {"offshore": self._offshore, "data_missing": True}))
            return
        if self._data_missing:
            self._data_missing = False
            log.info("offshore: coastline data available again")

        self._last_fix = (lat, lon)
        self._gps_ok = True
        if coast_nm is None:
            self._last_coast_nm = None
            self._gps_off = True
        else:
            self._last_coast_nm = coast_nm
            if not self._gps_off and coast_nm > self.limit_nm:
                self._gps_off = True
            elif self._gps_off and coast_nm < (self.limit_nm - self.hysteresis_nm):
                self._gps_off = False

    def _transition(self, offshore: bool, lat: float, lon: float, coast_nm: float | None,
                    why: str | None = None) -> None:
        prev = self._offshore
        self._offshore = offshore
        direction = "offshore" if offshore else "inshore"
        dist_str = f"{coast_nm:.1f} NM from coast" if coast_nm is not None else "outside coverage (open ocean)"
        if why:
            dist_str = f"{why}; {dist_str if coast_nm is not None else 'GPS coast distance unknown'}"

        if self.dry_run:
            log.info("offshore DRY RUN: would log transition %s -> %s at %.4f, %.4f (%s)",
                     "offshore" if prev else "inshore", direction, lat, lon, dist_str)
        else:
            log.info("offshore: %s -> %s at %.4f, %.4f (%s)",
                     "offshore" if prev else "inshore", direction, lat, lon, dist_str)

        self._add_event(
            f"{'Offshore' if offshore else 'Inshore'}: {dist_str} at {lat:.4f}, {lon:.4f}",
            {"offshore": offshore, "coast_nm": coast_nm, "lat": lat, "lon": lon},
        )

        self._last_reconcile = self._last_compute
        threading.Thread(target=self._run_transition, args=(offshore,), name="offshore-throttle", daemon=True).start()

    def _add_event(self, text: str, data: dict) -> None:
        with self._ev_lock:
            self._events.append((text, data))

    def _run_transition(self, offshore: bool) -> None:
        try:
            (self.throttle.on_offshore if offshore else self.throttle.on_inshore)()
        except Exception:
            log.exception("offshore throttle action raised")
            self.throttle.fault = True
        self._report_fault_change()

    def _maybe_reconcile(self, now: float) -> None:
        if self.throttle.dry_run or now - self._last_reconcile < self.reconcile_period:
            return
        self._last_reconcile = now
        threading.Thread(target=self._run_reconcile, args=(self._offshore,), name="offshore-reconcile",
                         daemon=True).start()

    def _run_reconcile(self, offshore: bool) -> None:
        try:
            actions = self.throttle.reconcile(offshore)
        except Exception:
            log.exception("offshore throttle reconcile raised")
            self.throttle.fault = True
            actions = []
        for comp, what, ok in actions:
            self._add_event(f"Offshore throttle reconcile: {comp}: {what} ({'ok' if ok else 'FAILED'})",
                            {"component": comp, "what": what, "ok": ok, "offshore": offshore})
        self._report_fault_change()

    def _report_fault_change(self) -> None:
        fault = bool(self.throttle.fault)
        if fault == self._fault_reported:
            return
        self._fault_reported = fault
        if fault:
            self._add_event(
                f"Offshore throttle FAULT: could not apply/verify the {'offshore' if self._offshore else 'inshore'} "
                f"state on the router / Syncthing; retrying every {self.reconcile_period:.0f} s",
                {"fault": True, "offshore": self._offshore})
        else:
            self._add_event("Offshore throttle recovered: router matches the engine again",
                            {"fault": False, "offshore": self._offshore})

    def _current_signals(self) -> dict[str, Any]:
        result: dict[str, Any] = {self.active_signal: self._offshore,
                                  self.fault_signal: bool(self.throttle.fault)}
        if self._last_coast_nm is not None:
            result[self.coast_signal] = self._last_coast_nm
        return result

    def drain(self) -> list[tuple[str, dict]]:
        with self._ev_lock:
            out, self._events = self._events, []
        return out
