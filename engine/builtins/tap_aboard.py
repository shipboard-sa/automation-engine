"""
Purpose: A crew tap counts as someone aboard.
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

from ..conditions import duration

CLOCK_SLACK_S = 60.0


class TapAboard:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time):
        cfg = cfg or {}
        self.wall = wall
        self.hold_s = duration(cfg.get("hold", "2h"))
        self.sources = frozenset(f"api:{s}" for s in cfg.get("by") or [])
        self.since: float | None = None
        self.by = ""
        self.file: str | None = None

    def note(self, by: str) -> bool:
        if by not in self.sources:
            return False
        self.since, self.by = self.wall(), by
        self._save()
        return True

    def leave(self, by: str) -> None:
        if by in self.sources and self.since is not None:
            self._clear()

    def tick(self) -> bool:
        if self.since is None:
            return False
        age = self.wall() - self.since
        if age >= self.hold_s or age < -CLOCK_SLACK_S:
            self._clear()
            return False
        return True

    def _clear(self) -> None:
        self.since, self.by = None, ""
        self._save()

    def _save(self) -> None:
        if not self.file:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"since": self.since, "by": self.by} if self.since is not None else {}))
        tmp.replace(p)

    def restore(self) -> bool:
        if not self.file:
            return False
        try:
            d = json.loads(Path(self.file).read_text())
            since = float(d["since"])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        age = self.wall() - since
        if age >= self.hold_s or age < -CLOCK_SLACK_S:
            return False
        self.since, self.by = since, str(d.get("by", ""))
        return True
