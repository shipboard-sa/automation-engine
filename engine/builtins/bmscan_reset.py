"""
Purpose: Pulse a reset relay when battery telemetry goes silent.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from ..signals import SignalTable

log = logging.getLogger("engine.bmscan_reset")

DEFAULTS = {
    "detect_stale_s": 60,
    "pulse_ms": 1500,
    "settle_s": 30,
    "retry_interval_s": 60,
    "max_retries": 3,
}


class BmsCanReset:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.dry_run: bool = cfg.get("dry_run", True)
        self.output: str = cfg.get("output", "bmscan_reset")
        self.detect_stale_s: float = cfg.get("detect_stale_s", DEFAULTS["detect_stale_s"])
        self.pulse_ms: int = cfg.get("pulse_ms", DEFAULTS["pulse_ms"])
        self.settle_s: float = cfg.get("settle_s", DEFAULTS["settle_s"])
        self.retry_interval_s: float = cfg.get("retry_interval_s", DEFAULTS["retry_interval_s"])
        self.max_retries: int = cfg.get("max_retries", DEFAULTS["max_retries"])
        self.bms_signal: str = cfg.get("bms_signal", "sk.bms_n2k_v")
        self.cerbo_signal: str = cfg.get("cerbo_signal", "sk.cerbo_n2k_v")
        self.ssm_signal: str = cfg.get("ssm_signal", "sk.ssm1_max_cell")
        self.flood_signals: list[str] = cfg.get("flood_signals", ["io.high_water_salon", "io.high_water_bow"])

        self._dropout_detected = False
        self._pulse_sent_at: float | None = None
        self._pulse_off_at: float | None = None
        self._attempt = 0
        self._last_attempt_at: float | None = None
        self._alarmed = False
        self._unheard_since: float | None = None
        self.events: list[tuple[str, dict]] = []

    def _bms_stale(self, table: SignalTable, now: float) -> bool:
        r = table.read(self.bms_signal, now)
        return not r.known

    def _cerbo_alive(self, table: SignalTable, now: float) -> bool:
        r = table.read(self.cerbo_signal, now)
        return r.known and r.value is not None

    def _ssm_healthy(self, table: SignalTable, now: float) -> bool:
        r = table.read(self.ssm_signal, now)
        return r.known

    def _flood_active(self, table: SignalTable, now: float) -> bool:
        for sig in self.flood_signals:
            r = table.read(sig, now)
            if r.known and r.value is True:
                return True
        return False

    def _bms_stale_duration(self, table: SignalTable, now: float) -> float | None:
        r = table.read(self.bms_signal, now)
        if r.known:
            return None
        if r.age is not None:
            return r.age
        return self._unheard_duration(table, r.simulated, now)

    def _unheard_duration(self, table: SignalTable, bms_simulated: bool, now: float) -> float | None:
        cerbo = table.read(self.cerbo_signal, now)
        if bms_simulated or cerbo.simulated or not self._cerbo_alive(table, now):
            self._unheard_since = None
            return None
        if self._unheard_since is None:
            self._unheard_since = now
        gone = now - self._unheard_since
        return gone if gone >= table.max_age(self.bms_signal) else None

    def tick(self, table: SignalTable, now: float) -> dict[str, bool]:
        writes: dict[str, bool] = {}

        if self._pulse_off_at is not None and now >= self._pulse_off_at:
            writes[self.output] = False
            log.info("BMS-CAN reset pulse OFF (attempt %d)", self._attempt)
            self._pulse_off_at = None
            self._pulse_sent_at = now

        bms_back = not self._bms_stale(table, now)

        if bms_back and self._dropout_detected:
            if self._pulse_off_at is not None:
                writes[self.output] = False
                log.info("BMS-CAN reset pulse OFF (attempt %d, BMS back during the pulse)", self._attempt)
                self._pulse_sent_at = now
            if self._attempt > 0 and self._pulse_sent_at is not None:
                self.events.append((
                    f"BMS-CAN RECOVERED after reset attempt {self._attempt} "
                    f"({now - self._pulse_sent_at:.0f} s after pulse)",
                    {"recovered": True, "attempt": self._attempt}
                ))
                log.info("BMS-CAN recovered after attempt %d", self._attempt)
            self._reset_state()
            return writes

        if bms_back:
            return writes

        stale_dur = self._bms_stale_duration(table, now)
        if stale_dur is None or stale_dur < self.detect_stale_s:
            return writes

        if not self._cerbo_alive(table, now):
            return writes
        if not self._ssm_healthy(table, now):
            return writes
        if self._flood_active(table, now):
            return writes

        self._dropout_detected = True

        if self._pulse_off_at is not None:
            return writes
        if self._pulse_sent_at is not None and now - self._pulse_sent_at < self.settle_s:
            return writes

        if self._alarmed:
            return writes

        if self._last_attempt_at is not None and now - self._last_attempt_at < self.retry_interval_s:
            return writes

        if self._attempt >= self.max_retries:
            self._alarmed = True
            self.events.append((
                f"ALARM BMS-CAN RESET FAILED: {self.max_retries} automated reset attempts failed — "
                f"check the BMS cable by hand",
                {"failed": True, "attempts": self.max_retries}
            ))
            log.warning("BMS-CAN reset exhausted %d attempts", self.max_retries)
            return writes

        self._attempt += 1
        self._last_attempt_at = now

        if self.dry_run:
            self.events.append((
                f"BMS-CAN reset attempt {self._attempt} (DRY RUN — relay not pulsed, "
                f"stale {stale_dur:.0f} s)",
                {"dry_run": True, "attempt": self._attempt, "stale_s": round(stale_dur)}
            ))
            log.info("BMS-CAN reset attempt %d DRY RUN (stale %.0f s)", self._attempt, stale_dur)
            self._pulse_sent_at = now
        else:
            writes[self.output] = True
            self._pulse_off_at = now + self.pulse_ms / 1000.0
            self.events.append((
                f"BMS-CAN reset attempt {self._attempt} — reset relay pulse {self.pulse_ms} ms "
                f"(stale {stale_dur:.0f} s)",
                {"dry_run": False, "attempt": self._attempt, "stale_s": round(stale_dur)}
            ))
            log.info("BMS-CAN reset attempt %d PULSE %d ms (stale %.0f s)",
                     self._attempt, self.pulse_ms, stale_dur)

        return writes

    def _reset_state(self) -> None:
        self._dropout_detected = False
        self._pulse_sent_at = None
        self._pulse_off_at = None
        self._attempt = 0
        self._last_attempt_at = None
        self._alarmed = False

    @property
    def failed(self) -> bool:
        return self._alarmed and not self.dry_run

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def view(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "dropout_detected": self._dropout_detected,
            "attempt": self._attempt,
            "max_retries": self.max_retries,
            "alarmed": self._alarmed,
        }
