"""
Purpose: Forward SignalK notifications into the engine's alarms.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Any

from ..conditions import Condition, Ctx, build
from ..rules import Request

ALARM_STATES = ("alert", "warn", "alarm", "emergency")
SEVERITIES = ("EMERGENCY", "ALARM", "NOTICE", "LOG")


@dataclass
class Entry:
    id: str
    match: str
    source: str | None
    states: dict[str, str]
    message: str
    when: Condition | None = None
    mode: str = "dry_run"
    hold_s: float = 0


@dataclass
class _Note:
    state: str
    message: str
    source: str
    at: float


@dataclass
class Forwarder:
    entries: list[Entry] = field(default_factory=list)
    notes: dict[str, _Note] = field(default_factory=dict)
    raised: dict[str, str] = field(default_factory=dict)
    unlisted: dict[str, int] = field(default_factory=dict)
    alarm_since: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_config(cls, rows: list[dict] | None, known_signals: set[str]) -> "Forwarder":
        return cls([parse_entry(r, known_signals) for r in rows or []])

    def update(self, path: str, value: Any, source: str, now: float) -> None:
        if isinstance(value, dict):
            state, msg = str(value.get("state") or "normal"), str(value.get("message") or "")
        elif value is None:
            state, msg = "normal", ""
        else:
            state, msg = str(value), ""
        self.notes[path] = _Note(state, msg, source, now)
        if state in ALARM_STATES and not any(self._matches(e, path, source) for e in self.entries):
            self.unlisted[path] = self.unlisted.get(path, 0) + 1

    def forget(self) -> None:
        self.notes.clear()

    def tick(self, table, now: float) -> list[Request]:
        want: dict[str, tuple[str, str, float]] = {}
        for path, n in self.notes.items():
            for e in self.entries:
                sev = e.states.get(n.state)
                if sev is None or not self._matches(e, path, n.source):
                    continue
                if e.when is not None and not e.when.evaluate(Ctx(table, now)).met:
                    continue
                text = e.message.format(message=n.message or path.rsplit(".", 1)[-1], path=path, state=n.state)
                want[f"{e.id}:{path}"] = (sev, f"{sev} {text}", e.hold_s)
                break
        out: list[Request] = []
        for key, (sev, text, hold_s) in want.items():
            if self.raised.get(key) != sev:
                if hold_s > 0 and key not in self.raised:
                    if key not in self.alarm_since:
                        self.alarm_since[key] = now
                    if now - self.alarm_since[key] < hold_s:
                        continue
                self.alarm_since.pop(key, None)
                self.raised[key] = sev
                cause = self.cause(key, now)
                if self.mode_of(key) == "live":
                    out.append(Request("alarm", key, {"severity": sev, "message": text, "cause": cause}))
                else:
                    out.append(Request("event", key, {"what": f"DRY RUN would raise {text}", "cause": cause}))
        for key in [k for k in self.raised if k not in want and k.split(":", 1)[1] in self.notes]:
            sev = self.raised.pop(key)
            self.alarm_since.pop(key, None)
            cause = self.cause(key, now)
            out.append(Request("clear", key, {"severity": sev, "cause": cause}) if self.mode_of(key) == "live"
                       else Request("event", key, {"what": f"DRY RUN would clear {sev}", "cause": cause}))
        for key in [k for k in self.alarm_since if k not in want]:
            self.alarm_since.pop(key)
        return out

    def cause(self, key: str, now: float) -> dict:
        path = key.split(":", 1)[1]
        n = self.notes.get(path)
        if n is None:
            return {"path": path}
        return {"path": path, "state": n.state, "device_message": n.message, "source": n.source,
                "age_s": round(max(0.0, now - n.at), 3)}

    def mode_of(self, key: str) -> str:
        eid = key.split(":", 1)[0]
        return next((e.mode for e in self.entries if e.id == eid), "dry_run")

    def snapshot(self, table, ann, now: float) -> list[dict]:
        STATE_ORDER = {"emergency": 0, "alarm": 1, "warn": 2, "alert": 3, "normal": 4}
        out = []
        for path, n in self.notes.items():
            entry, sev, mode = None, None, None
            for e in self.entries:
                if not self._matches(e, path, n.source):
                    continue
                s = e.states.get(n.state)
                if e.when is not None and not e.when.evaluate(Ctx(table, now)).met:
                    continue
                entry, sev, mode = e, s, e.mode
                break
            key = f"{entry.id}:{path}" if entry else None
            raised = key is not None and key in self.raised
            acked = raised and key in ann.acked
            out.append({
                "path": path,
                "state": n.state,
                "message": n.message,
                "source": n.source,
                "age_s": round(max(0.0, now - n.at), 1),
                "forwarded": entry is not None,
                "entry_id": entry.id if entry else None,
                "severity": sev,
                "mode": mode,
                "raised": raised,
                "acked": acked,
                "unlisted_hits": self.unlisted.get(path),
            })
        out.sort(key=lambda r: (STATE_ORDER.get(r["state"], 5), r["age_s"]))
        return out

    @staticmethod
    def _matches(e: Entry, path: str, source: str) -> bool:
        return fnmatch.fnmatchcase(path, e.match) and (e.source is None or fnmatch.fnmatchcase(source or "", e.source))


def parse_entry(row: dict, known_signals: set[str]) -> Entry:
    extra = set(row) - {"id", "match", "source", "states", "message", "when", "note", "mode", "hold_s"}
    if extra:
        raise ValueError(f"forward {row.get('id')}: unknown key(s) {sorted(extra)}")
    if not row.get("id") or not row.get("match"):
        raise ValueError(f"forward entry needs id + match: {row!r}")
    if not str(row["match"]).startswith("notifications."):
        raise ValueError(f"forward {row['id']}: match must be a notifications.* pattern")
    states = row.get("states") or {"alarm": "ALARM", "emergency": "EMERGENCY"}
    for st, sev in states.items():
        if st not in ALARM_STATES or sev not in SEVERITIES:
            raise ValueError(f"forward {row['id']}: states map {st}: {sev} - state in {ALARM_STATES}, severity in {SEVERITIES}")
    when = build(row["when"], known_signals) if row.get("when") else None
    mode = row.get("mode", "dry_run")
    if mode not in ("dry_run", "live"):
        raise ValueError(f"forward {row['id']}: mode must be dry_run or live")
    hold_s = float(row.get("hold_s", 0))
    if hold_s < 0:
        raise ValueError(f"forward {row['id']}: hold_s must be >= 0")
    return Entry(str(row["id"]), str(row["match"]), row.get("source"), dict(states),
                 str(row.get("message") or "{message}"), when, mode, hold_s)
