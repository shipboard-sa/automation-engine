"""
Purpose: Cold box restock hold-off.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..conditions import duration

BOXES = ("fridge", "engel", "fz_aft", "fz_fwd")
ANSWERS = ("restock", "yes", "no")


class AlarmUp(Exception):
    def __init__(self, box: str, label: str):
        super().__init__(f"the {label} alarm is already up - no restock hold; it clears when the box is back under "
                         f"its limit")
        self.box = box


class _Mark:
    def __init__(self, kind: str, until: float, since: float, by: str, source: str):
        self.kind, self.until, self.since, self.by, self.source = kind, until, since, by, source

    def as_json(self) -> dict:
        return {"kind": self.kind, "until": self.until, "since": self.since, "by": self.by, "source": self.source}


class RestockWatch:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.hold_s = duration(cfg.get("hold", "2h"))
        self.denied_s = duration(cfg.get("denied", "2h"))
        boxes = cfg.get("boxes") or {}
        self.boxes: dict[str, dict] = {k: dict(boxes[k]) for k in BOXES if k in boxes}
        self.marks: dict[str, _Mark] = {}
        self.file: str | None = None
        self.events: list[tuple[str, dict]] = []

    def mark(self, box: str, answer: str, by: str = "", source: str = "") -> _Mark:
        if box not in self.boxes:
            raise KeyError(box)
        if answer not in ANSWERS:
            raise ValueError(f"answer must be one of {list(ANSWERS)}")
        w = self.wall()
        if answer == "no":
            m = _Mark("denied", w + self.denied_s, w, by, source or "answer")
            text = f"{self.label(box)}: NOT expected (by {by or '?'}) - its alarm fires now while over the limit"
        else:
            m = _Mark("hold", w + self.hold_s, w, by, source or ("expected" if answer == "yes" else "restock"))
            why = "expected - YES" if answer == "yes" else f"restocked ({m.source})"
            text = (f"{self.label(box)}: {why} by {by or '?'} - its alarm waits {self.hold_s / 3600:g} h "
                    f"while it cools down")
        self.marks[box] = m
        self.events.append((text, {"box": box, "answer": answer, "by": by, "source": m.source, "until": self._iso(m.until)}))
        self._save()
        return m

    def label(self, box: str) -> str:
        return str((self.boxes.get(box) or {}).get("label", box))

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: m.as_json() for k, m in self.marks.items()}))
        tmp.replace(p)

    def restore(self) -> list[str]:
        if not self.file:
            return []
        try:
            d = json.loads(Path(self.file).read_text())
        except (OSError, ValueError):
            return []
        out, w = [], self.wall()
        for box, m in (d or {}).items():
            try:
                mk = _Mark(str(m["kind"]), float(m["until"]), float(m["since"]), str(m.get("by", "")),
                           str(m.get("source", "")))
            except (KeyError, TypeError, ValueError):
                continue
            if box in self.boxes and mk.kind in ("hold", "denied") and mk.until > w:
                self.marks[box] = mk
                out.append(box)
        return out

    def tick(self) -> dict[str, tuple[bool, bool]]:
        w = self.wall()
        for box, m in list(self.marks.items()):
            if w >= m.until:
                del self.marks[box]
                what = "hold" if m.kind == "hold" else "'not expected'"
                self.events.append((f"{self.label(box)}: restock {what} ended", {"box": box, "ended": m.kind}))
                self._save()
        out = {}
        for box in BOXES:
            m = self.marks.get(box)
            out[box] = (bool(m and m.kind == "hold"), bool(m and m.kind == "denied"))
        return out

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev

    @staticmethod
    def _iso(w: float) -> str:
        return datetime.fromtimestamp(w, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def view(self, asking: set[str] | None = None, alarming: set[str] | None = None) -> dict:
        asking, alarming = asking or set(), alarming or set()
        out = {}
        for box, c in self.boxes.items():
            m = self.marks.get(box)
            out[box] = {"label": c.get("label", box), "ask_rule": c.get("ask_rule"),
                        "asking": c.get("ask_rule") in asking,
                        "alarm": c.get("alarm_rule") in alarming,
                        "mark": None if not m else {"kind": m.kind, "since": self._iso(m.since),
                                                    "until": self._iso(m.until), "by": m.by, "source": m.source}}
        return {"boxes": out, "hold_h": self.hold_s / 3600}
