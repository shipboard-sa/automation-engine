"""
Purpose: Backup phone alerts through an ntfy topic.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core import Event

log = logging.getLogger("engine.ntfy")

RANK = {"EMERGENCY": 3, "ALARM": 2, "NOTICE": 1, "LOG": 0}
PRIORITY_MAP = {"EMERGENCY": 5, "ALARM": 4, "NOTICE": 3}
USER_AGENT = "boat-automation/ntfy"


@dataclass
class _Job:
    title: str
    message: str
    priority: int
    tags: str
    rule: str
    severity: str
    attempts: int = 0
    next_try: float = 0.0


def from_config(cfg: dict) -> tuple[str, str, bool]:
    from .notifier import load_env_file

    env = {**load_env_file(cfg.get("secrets_file")), **os.environ}
    server_url = cfg.get("server_url", "https://ntfy.sh")
    topic = env.get(cfg.get("topic_env", "NTFY_TOPIC"), "")
    dry_run = cfg.get("dry_run", True)
    return server_url, topic, dry_run


class NtfyPublisher:

    def __init__(self, server_url: str, topic: str, *, dry_run: bool = True,
                 min_severity: str = "NOTICE",
                 title: str = "Boat",
                 backoff: tuple[float, float] = (5.0, 120.0),
                 clock: Callable[[], float] = time.monotonic):
        self.server_url = server_url.rstrip("/")
        self.topic = topic
        self.dry_run = dry_run
        self.min_severity = min_severity
        self.title = title
        self.backoff_min, self.backoff_max = backoff
        self.clock = clock
        self.jobs: deque[_Job] = deque()
        self.stats = {"sent": 0, "failed": 0, "dry_run": 0, "skipped_sim": 0}
        self.audit: Callable[..., None] | None = None
        try:
            import certifi
            self._ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            self._ctx = ssl.create_default_context()

    def _wants(self, severity: str) -> bool:
        return RANK.get(severity, 0) >= RANK.get(self.min_severity, 1) and severity in PRIORITY_MAP

    def on_event(self, ev: Event) -> None:
        if ev.kind != "alarm" or not self._wants(ev.severity):
            return
        if ev.simulated:
            self.stats["skipped_sim"] += 1
            return
        if not self.topic:
            return
        msg = ev.data.get("message") or ev.what
        priority = PRIORITY_MAP.get(ev.severity, 3)
        self.jobs.append(_Job(
            title=f"{ev.severity} {ev.source} - {self.title}",
            message=msg,
            priority=priority,
            tags=ev.source,
            rule=ev.source,
            severity=ev.severity,
        ))
        self._do_audit(ev.source, "queued", {"severity": ev.severity})

    def on_clear(self, ev: Event) -> None:
        if ev.simulated or not self.topic:
            return
        if ev.severity not in ("EMERGENCY", "ALARM"):
            return
        self.jobs.append(_Job(
            title=f"CLEARED {ev.source} - {self.title}",
            message=ev.what or f"{ev.source} cleared",
            priority=2,
            tags=ev.source,
            rule=ev.source,
            severity="clear",
        ))

    def _publish(self, job: _Job) -> dict:
        url = f"{self.server_url}/{self.topic}"
        headers = {
            "Title": job.title,
            "Priority": str(job.priority),
            "Tags": job.tags,
            "User-Agent": USER_AGENT,
        }
        body = job.message.encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, context=self._ctx, timeout=15.0) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                resp = json.load(e)
            except ValueError:
                resp = {}
            return {"error": True, "http": e.code, **resp}

    async def step(self) -> None:
        now = self.clock()
        while self.jobs and self.jobs[0].next_try <= now:
            job = self.jobs[0]
            if self.dry_run:
                self.jobs.popleft()
                self.stats["dry_run"] += 1
                log.info("ntfy DRY RUN: %s — %s", job.title, job.message)
                self._do_audit(job.rule, "dry_run", {"severity": job.severity})
                continue
            try:
                res = await asyncio.to_thread(self._publish, job)
            except OSError as e:
                res = {"error": True, "offline": str(e)}
            if not res.get("error"):
                self.jobs.popleft()
                self.stats["sent"] += 1
                log.info("ntfy: sent %s %s", job.severity, job.rule)
                self._do_audit(job.rule, "sent", {"severity": job.severity})
                continue
            if res.get("offline") or res.get("http", 500) >= 500 or res.get("http") == 429:
                job.attempts += 1
                job.next_try = now + min(self.backoff_max, self.backoff_min * 2 ** (job.attempts - 1))
                if job.attempts in (1, 5):
                    log.warning("ntfy: %s failed (%s) — retry", job.rule, res)
                break
            self.jobs.popleft()
            self.stats["failed"] += 1
            log.error("ntfy: %s REJECTED: %s", job.rule, res)
            self._do_audit(job.rule, "failed", {"error": str(res)})

    async def run(self, stop: asyncio.Event, period: float = 1.0) -> None:
        while not stop.is_set():
            try:
                await self.step()
            except Exception:
                log.exception("ntfy step failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=period)
            except asyncio.TimeoutError:
                pass

    def _do_audit(self, rule: str, status: str, detail: dict | None = None) -> None:
        if self.audit is None:
            return
        try:
            self.audit(rule, "ntfy", "topic", status, detail)
        except Exception:
            log.exception("ntfy audit row failed")
