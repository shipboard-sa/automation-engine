"""
Purpose: Derive running / not-running booleans from analog current sensors.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

log = logging.getLogger("engine.analog_derive")


@dataclass
class Derivation:
    source: str
    output: str
    direction: str
    on_threshold: int
    off_threshold: int
    profile: str
    last_state: bool | None = None
    _run_start: float = 0.0
    _run_min: int = 0
    _run_max: int = 0
    _run_sum: int = 0
    _run_count: int = 0


@dataclass
class SpreadDerivation:
    source: str
    output: str
    window: int
    spread_on: int
    spread_off: int
    profile: str
    last_state: bool | None = None
    _samples: deque = field(default_factory=deque)
    _run_start: float = 0.0
    _run_min: int = 0
    _run_max: int = 0
    _run_sum: int = 0
    _run_count: int = 0


@dataclass
class BaselineDerivation:
    source: str
    output: str
    rise_on: int
    rise_off: int
    abs_on: int
    on_threshold: int
    off_threshold: int
    window: int
    warmup: int
    floor: int
    profile: str
    last_state: bool | None = None
    base: float | None = None
    _samples: deque = field(default_factory=deque)
    _sampled: float | None = None
    _seen: float | None = None
    _run_start: float = 0.0
    _run_min: int = 0
    _run_max: int = 0
    _run_sum: int = 0
    _run_count: int = 0

    def step(self, mv: int, now: float) -> bool:
        if self._seen is not None and now - self._seen > self.window:
            self._samples.clear()
            self._sampled = None
        self._seen = now
        if mv < self.floor:
            return False
        if not self.last_state:
            self.base = median(self._samples) if len(self._samples) >= self.warmup else None
        if self.base is None:
            on = mv >= (self.off_threshold if self.last_state else self.on_threshold)
        else:
            on = mv - self.base >= (self.rise_off if self.last_state else self.rise_on)
        on = on or mv >= self.abs_on
        if not on and (self._sampled is None or now - self._sampled >= 1.0):
            self._samples.append(mv)
            self._sampled = now
        return on


class DerivedSignals:

    def __init__(self, cfg: list[dict] | None = None, audit_path: Path | None = None):
        self.derivations: list[Derivation] = []
        self.spread_derivations: list[SpreadDerivation] = []
        self.baseline_derivations: list[BaselineDerivation] = []
        self._audit_path = audit_path
        for entry in (cfg or []):
            mode = entry.get("mode", "threshold")
            if mode == "spread":
                sd = SpreadDerivation(
                    source=entry["source"],
                    output=entry["output"],
                    window=int(entry.get("window", 8)),
                    spread_on=int(entry["spread_on"]),
                    spread_off=int(entry["spread_off"]),
                    profile=entry.get("profile", ""),
                    _samples=deque(maxlen=int(entry.get("window", 8))),
                )
                self.spread_derivations.append(sd)
            elif mode == "baseline":
                window = int(entry.get("window", 180))
                bd = BaselineDerivation(
                    source=entry["source"],
                    output=entry["output"],
                    rise_on=int(entry["rise_on"]),
                    rise_off=int(entry["rise_off"]),
                    abs_on=int(entry["abs_on"]),
                    on_threshold=int(entry["on_threshold"]),
                    off_threshold=int(entry["off_threshold"]),
                    window=window,
                    warmup=int(entry.get("warmup", 60)),
                    floor=int(entry.get("floor", 0)),
                    profile=entry.get("profile", ""),
                    _samples=deque(maxlen=window),
                )
                if not 0 < bd.rise_off < bd.rise_on:
                    raise ValueError(f"analog_derive {bd.output}: baseline needs 0 < rise_off < rise_on")
                if not bd.off_threshold < bd.on_threshold <= bd.abs_on:
                    raise ValueError(f"analog_derive {bd.output}: baseline needs off_threshold < on_threshold <= abs_on")
                if not 0 < bd.warmup <= bd.window:
                    raise ValueError(f"analog_derive {bd.output}: baseline needs 0 < warmup <= window")
                self.baseline_derivations.append(bd)
            elif mode != "threshold":
                raise ValueError(f"analog_derive {entry.get('output')}: unknown mode {mode!r}")
            else:
                d = Derivation(
                    source=entry["source"],
                    output=entry["output"],
                    direction=entry.get("direction", "above"),
                    on_threshold=int(entry["on_threshold"]),
                    off_threshold=int(entry["off_threshold"]),
                    profile=entry.get("profile", ""),
                )
                if d.direction not in ("above", "below"):
                    raise ValueError(f"analog_derive {d.output}: direction must be 'above' or 'below', got {d.direction!r}")
                if d.direction == "above" and d.off_threshold >= d.on_threshold:
                    raise ValueError(f"analog_derive {d.output}: direction=above requires off_threshold < on_threshold")
                if d.direction == "below" and d.off_threshold <= d.on_threshold:
                    raise ValueError(f"analog_derive {d.output}: direction=below requires off_threshold > on_threshold")
                self.derivations.append(d)
        every = self.derivations + self.baseline_derivations + self.spread_derivations
        if every:
            log.info("analog_derive: %d derivation(s) configured (%d threshold, %d baseline, %d spread): %s",
                     len(every), len(self.derivations), len(self.baseline_derivations), len(self.spread_derivations),
                     ", ".join(d.output for d in every))
        if self._audit_path:
            log.info("analog_derive: audit log -> %s", self._audit_path)

    def _audit(self, record: dict) -> None:
        if not self._audit_path:
            return
        record["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            with open(self._audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError as e:
            log.warning("analog_derive: audit write failed: %s", e)

    def _on_start(self, output: str, source: str, mv: int, now: float) -> None:
        self._audit({"event": "start", "signal": output, "source": source, "raw_mv": mv})

    def _on_stop(self, output: str, source: str, mv: int, now: float,
                 start: float, mn: int, mx: int, sm: int, cnt: int) -> None:
        dur = now - start if start > 0 else 0
        rec = {"event": "stop", "signal": output, "source": source, "raw_mv": mv,
               "duration_s": round(dur, 1)}
        if cnt > 0:
            rec["min_mv"] = mn
            rec["max_mv"] = mx
            rec["avg_mv"] = round(sm / cnt)
            rec["samples"] = cnt
        self._audit(rec)

    def evaluate(self, table, now: float, source: str = "analog_derive") -> bool:
        changed = False
        changed |= self._eval_threshold(table, now, source)
        changed |= self._eval_baseline(table, now, source)
        changed |= self._eval_spread(table, now, source)
        return changed

    def _eval_baseline(self, table, now: float, source: str) -> bool:
        changed = False
        for d in self.baseline_derivations:
            r = table.read(d.source, now)
            if not r.known or r.value is None:
                continue
            mv = r.value
            on = d.step(mv, now)
            if d.last_state:
                d._run_min = min(d._run_min, mv)
                d._run_max = max(d._run_max, mv)
                d._run_sum += mv
                d._run_count += 1
            if on != d.last_state:
                if d.last_state is not None:
                    log.info("analog_derive %s: %s -> %s (raw %d mV, resting %s, rise on=%d off=%d)",
                             d.output, d.last_state, on, mv, "unknown" if d.base is None else f"{d.base:.0f}",
                             d.rise_on, d.rise_off)
                if on:
                    d._run_start = now
                    d._run_min = d._run_max = d._run_sum = mv
                    d._run_count = 1
                    self._on_start(d.output, d.source, mv, now)
                elif d.last_state:
                    self._on_stop(d.output, d.source, mv, now,
                                  d._run_start, d._run_min, d._run_max, d._run_sum, d._run_count)
                d.last_state = on
                changed = True
            table.update(d.output, on, now, source)
        return changed

    def _eval_threshold(self, table, now: float, source: str) -> bool:
        changed = False
        for d in self.derivations:
            r = table.read(d.source, now)
            if not r.known or r.value is None:
                continue
            mv = r.value
            if d.direction == "above":
                if d.last_state is None or not d.last_state:
                    on = mv >= d.on_threshold
                else:
                    on = mv >= d.off_threshold
            else:
                if d.last_state is None or not d.last_state:
                    on = mv <= d.on_threshold
                else:
                    on = mv <= d.off_threshold

            if d.last_state and d.last_state is not None:
                d._run_min = min(d._run_min, mv)
                d._run_max = max(d._run_max, mv)
                d._run_sum += mv
                d._run_count += 1

            if on != d.last_state:
                if d.last_state is not None:
                    log.info("analog_derive %s: %s -> %s (raw %d mV, thresholds on=%d off=%d %s)",
                             d.output, d.last_state, on, mv, d.on_threshold, d.off_threshold, d.direction)
                if on:
                    d._run_start = now
                    d._run_min = mv
                    d._run_max = mv
                    d._run_sum = mv
                    d._run_count = 1
                    self._on_start(d.output, d.source, mv, now)
                elif d.last_state:
                    self._on_stop(d.output, d.source, mv, now,
                                  d._run_start, d._run_min, d._run_max, d._run_sum, d._run_count)
                d.last_state = on
                changed = True
            table.update(d.output, on, now, source)
        return changed

    def _eval_spread(self, table, now: float, source: str) -> bool:
        changed = False
        for sd in self.spread_derivations:
            r = table.read(sd.source, now)
            if not r.known or r.value is None:
                continue
            mv = r.value
            sd._samples.append(mv)
            if len(sd._samples) < 2:
                table.update(sd.output, sd.last_state or False, now, source)
                continue
            spread = max(sd._samples) - min(sd._samples)
            if sd.last_state is None or not sd.last_state:
                on = spread >= sd.spread_on
            else:
                on = spread >= sd.spread_off

            if sd.last_state and sd.last_state is not None:
                sd._run_min = min(sd._run_min, mv)
                sd._run_max = max(sd._run_max, mv)
                sd._run_sum += mv
                sd._run_count += 1

            if on != sd.last_state:
                if sd.last_state is not None:
                    log.info("analog_derive %s: %s -> %s (spread %d mV, window %d, thresholds on=%d off=%d)",
                             sd.output, sd.last_state, on, spread, len(sd._samples), sd.spread_on, sd.spread_off)
                if on:
                    sd._run_start = now
                    sd._run_min = mv
                    sd._run_max = mv
                    sd._run_sum = mv
                    sd._run_count = 1
                    self._on_start(sd.output, sd.source, mv, now)
                elif sd.last_state:
                    self._on_stop(sd.output, sd.source, mv, now,
                                  sd._run_start, sd._run_min, sd._run_max, sd._run_sum, sd._run_count)
                sd.last_state = on
                changed = True
            table.update(sd.output, on, now, source)
        return changed
