"""
Purpose: Inputs marked expected down: settled counts them, a masked rule quiets its alarm request only.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable


class Refused(Exception):
    pass


def parse(cfg: dict | None, known: set[str], problems: list[str] | None = None) -> tuple[dict, dict]:
    cfg = cfg or {}
    errs: list[str] = problems if problems is not None else []
    devices: dict[str, dict] = {}
    for k, d in (cfg.get("devices") or {}).items():
        sigs = list((d or {}).get("signals") or [])
        if not sigs:
            errs.append(f"engine.yml expected: device {k}: needs signals")
        for s in sigs:
            if s not in known:
                errs.append(f"engine.yml expected: device {k}: {s!r} is not a declared signal")
        devices[str(k)] = {"label": str((d or {}).get("label", k)), "signals": sigs}
    scenes: dict[str, dict] = {}
    for k, sc in (cfg.get("scenes") or {}).items():
        devs = list((sc or {}).get("devices") or [])
        for dv in devs:
            if dv not in devices:
                errs.append(f"engine.yml expected: scene {k}: {dv!r} is not a device")
        scenes[str(k)] = {"label": str((sc or {}).get("label", k)), "devices": devs}
    if problems is None and errs:
        raise ValueError("; ".join(errs))
    return devices, scenes


class ExpectedMarks:
    def __init__(self, cfg: dict | None, known: set[str] | None = None, wall: Callable[[], float] = time.time):
        self.wall = wall
        self.devices, self.scenes = parse(cfg, known if known is not None else set(_all_sigs(cfg)))
        self.marks: dict[str, dict] = {}
        self.bands: dict[str, dict] = {}
        self.active_scenes: dict[str, dict] = {}
        self.file: str | None = None
        self.events: list[tuple[str, dict]] = []

    def resolve(self, target: str, known: set[str]) -> tuple[str, list[str]]:
        if target in self.devices:
            return "device", list(self.devices[target]["signals"])
        if target in known:
            return "signal", [target]
        raise KeyError(target)

    def mark(self, signals: list[str], by: str, channel: str, why: str, via: str, ts0: dict[str, float | None]) -> list[str]:
        w = self.wall()
        done = []
        for s in signals:
            if s in self.marks:
                continue
            self.marks[s] = {"since": w, "by": by, "channel": channel, "why": why, "via": via, "ts0": ts0.get(s)}
            done.append(s)
        if done:
            self.events.append((f"EXPECTED DOWN {via}: {', '.join(done)} (by {by or '?'} via {channel or '?'}"
                                f"{', ' + why if why else ''})",
                                {"action": "mark", "via": via, "signals": done, "by": by, "channel": channel, "why": why}))
            self._save()
        return done

    def unmark(self, signals: list[str], by: str, reason: str) -> list[str]:
        done = [s for s in signals if self.marks.pop(s, None) is not None]
        if done:
            self.events.append((f"expected down ended ({reason}): {', '.join(done)}",
                                {"action": "unmark", "signals": done, "by": by, "reason": reason}))
            self._save()
        return done

    def mark_band(self, signal: str, low: float | None, high: float | None, by: str, channel: str, why: str) -> dict:
        if low is None and high is None:
            raise ValueError("a band needs low and / or high")
        if low is not None and high is not None and low > high:
            raise ValueError("band low is above high")
        b = {"low": low, "high": high, "since": self.wall(), "by": by, "channel": channel, "why": why}
        self.bands[signal] = b
        self.events.append((f"EXPECTED BAND {signal} {low if low is not None else '-'}..{high if high is not None else '-'}"
                            f" (by {by or '?'} via {channel or '?'}{', ' + why if why else ''})",
                            {"action": "band", "signal": signal, "low": low, "high": high, "by": by, "channel": channel}))
        self._save()
        return b

    def clear_band(self, signal: str, by: str, reason: str) -> bool:
        if self.bands.pop(signal, None) is None:
            return False
        self.events.append((f"expected band ended ({reason}): {signal}", {"action": "band_end", "signal": signal,
                                                                        "by": by, "reason": reason}))
        self._save()
        return True

    def scene_signals(self, name: str) -> list[str]:
        out: list[str] = []
        for dv in self.scenes[name]["devices"]:
            out += [s for s in self.devices[dv]["signals"] if s not in out]
        return out

    def tick(self, table, now: float) -> None:
        for s, m in list(self.marks.items()):
            try:
                r = table.read(s, now)
                ts = table.last_ts(s)
            except KeyError:
                continue
            if r.known and ts is not None and ts != m.get("ts0"):
                self.unmark([s], "", "input reports again")
        for s, b in list(self.bands.items()):
            try:
                r = table.read(s, now)
            except KeyError:
                continue
            if not r.known or isinstance(r.value, bool) or not isinstance(r.value, (int, float)):
                continue
            if (b["low"] is not None and r.value < b["low"]) or (b["high"] is not None and r.value > b["high"]):
                self.clear_band(s, "", f"value {r.value:g} left the band")
        for sc, a in list(self.active_scenes.items()):
            if not any(s in self.marks for s in a["marked"]):
                del self.active_scenes[sc]
                self.events.append((f"scene {sc} ended (every input reports again)", {"action": "scene_end", "scene": sc}))
                self._save()

    def masking(self, table, now: float) -> frozenset[str]:
        out = set(self.marks)
        for s, b in self.bands.items():
            try:
                r = table.read(s, now)
            except KeyError:
                continue
            if r.known and isinstance(r.value, (int, float)) and not isinstance(r.value, bool):
                if (b["low"] is None or r.value >= b["low"]) and (b["high"] is None or r.value <= b["high"]):
                    out.add(s)
        return frozenset(out)

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"marks": {k: {**v, "ts0": None} for k, v in self.marks.items()},
                                   "bands": self.bands, "scenes": self.active_scenes}))
        tmp.replace(p)

    def restore(self, known: set[str]) -> list[str]:
        if not self.file:
            return []
        try:
            d = json.loads(Path(self.file).read_text())
        except (OSError, ValueError):
            return []
        for s, m in ((d or {}).get("marks") or {}).items():
            if s in known and isinstance(m, dict):
                self.marks[s] = {**m, "ts0": None}
        for s, b in ((d or {}).get("bands") or {}).items():
            if s in known and isinstance(b, dict):
                self.bands[s] = b
        for sc, a in ((d or {}).get("scenes") or {}).items():
            if sc in self.scenes and isinstance(a, dict):
                self.active_scenes[sc] = a
        return sorted(self.marks)

    @staticmethod
    def _iso(w: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(w))

    def view(self, table=None, now: float = 0.0) -> dict:
        marks = {s: {"since": self._iso(m["since"]), "by": m["by"], "channel": m["channel"], "why": m["why"],
                     "via": m["via"]} for s, m in sorted(self.marks.items())}
        bands = {s: {**b, "since": self._iso(b["since"])} for s, b in sorted(self.bands.items())}
        devices = {}
        for k, d in self.devices.items():
            marked = [s for s in d["signals"] if s in self.marks]
            devices[k] = {"label": d["label"], "signals": d["signals"], "marked": marked,
                          "down": bool(marked) and len(marked) == len(d["signals"])}
        scenes = {k: {"label": sc["label"], "devices": sc["devices"], "active": k in self.active_scenes}
                  for k, sc in self.scenes.items()}
        return {"count": len(marks) + len(bands), "marks": marks, "bands": bands, "devices": devices,
                "scenes": scenes}


def _all_sigs(cfg: dict | None) -> list[str]:
    out: list[str] = []
    for d in ((cfg or {}).get("devices") or {}).values():
        out += list((d or {}).get("signals") or [])
    return out
