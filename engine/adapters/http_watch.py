"""
Purpose: Reachability / page watcher for net.* signals.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.request
from typing import Callable

log = logging.getLogger("engine.http_watch")


def http_json(url: str, timeout: float = 3.0):
    import json
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "boat-automation-engine/watch"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def http_get(url: str, timeout: float = 3.0) -> int:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "boat-automation-engine/watch"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return int(r.status)


def http_text(url: str, timeout: float = 3.0) -> str:
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "boat-automation-engine/watch"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(8192).decode("utf-8", errors="replace")


_WATCH_LINE = re.compile(r"^watch (OFF|ACQUIRING|LOCKED|CONSERVATIVE|ALARM)\b(.*)$", re.MULTILINE)
_WATCH_RADIUS = re.compile(r"\b\d+ m of (\d+) m\b")


def parse_anchor_watch(page: str) -> str | None:
    m = _WATCH_LINE.search(page)
    if m is None:
        return None
    state, rest = m.group(1), m.group(2)
    r = _WATCH_RADIUS.search(rest)
    return f"{state}:{r.group(1)}" if r and state != "OFF" else state


PAGE_PARSERS: dict[str, Callable[[str], object]] = {"anchor_watch": parse_anchor_watch}


class HttpWatch:
    def __init__(self, cfg, engine, get: Callable[[str], int] = http_get, clock: Callable[[], float] = time.monotonic,
                 get_json: Callable[[str], object] = http_json, get_text: Callable[[str], str] = http_text):
        self.engine, self.get, self.clock, self.get_json = engine, get, clock, get_json
        self.get_text = get_text
        self.targets = [(s.name, s.ref, s.period or 15.0) for s in cfg.signals.values() if s.source == "http"]
        self.parts = {s.name: s.part for s in cfg.signals.values() if s.source == "http" and s.part}
        self.parsers = {s.name: PAGE_PARSERS[s.parse] for s in cfg.signals.values()
                        if s.source == "http" and getattr(s, "parse", "")}
        self.last_ok: dict[str, bool] = {}

    def check(self, name: str, url: str) -> bool:
        value: object = True
        try:
            if name in self.parsers:
                value = self.parsers[name](self.get_text(url))
                ok = value is not None
            elif name in self.parts:
                body = self.get_json(url)
                value = body.get(self.parts[name]) if isinstance(body, dict) else None
                ok = value is not None
            else:
                ok = 200 <= self.get(url) < 400
        except Exception as e:
            ok = False
            if self.last_ok.get(name, True):
                log.warning("%s: %s not answering (%s)", name, url, e)
        if ok:
            self.engine.table.update(name, value, self.clock(), "http")
            if not self.last_ok.get(name, True):
                log.info("%s: %s answering again", name, url)
        self.last_ok[name] = ok
        return ok

    async def _one(self, name: str, url: str, period: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await asyncio.to_thread(self.check, name, url)
            try:
                await asyncio.wait_for(stop.wait(), timeout=period)
            except asyncio.TimeoutError:
                pass

    async def run(self, stop: asyncio.Event) -> None:
        if not self.targets:
            return
        await asyncio.gather(*(self._one(n, u, p, stop) for n, u, p in self.targets))
