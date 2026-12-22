"""
Purpose: Escalation coordinator: push, ntfy and SMS, with a persistent outbox.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Callable

from ..core import Event
from .delivery_outbox import DeliveryOutbox
from .ntfy_publisher import NtfyPublisher

log = logging.getLogger("engine.escalation")

SEVERITY_RANK = {"EMERGENCY": 3, "ALARM": 2, "NOTICE": 1, "LOG": 0}
TIER_CHANNELS = {
    2: ["ntfy", "pushover"],
    3: ["sms"],
    4: ["inreach"],
}


class EscalationManager:

    def __init__(self, outbox: DeliveryOutbox, ntfy: NtfyPublisher | None = None, *,
                 min_severity: str = "NOTICE",
                 escalation_timeout_s: float = 300.0,
                 clock: Callable[[], float] = time.time):
        self.outbox = outbox
        self.ntfy = ntfy
        self.min_severity = min_severity
        self.escalation_timeout = escalation_timeout_s
        self.clock = clock
        self.stats = {"alerts": 0, "clears": 0, "acks": 0, "escalations": 0}

    def _wants(self, severity: str | None) -> bool:
        if severity is None:
            return False
        return SEVERITY_RANK.get(severity, 0) >= SEVERITY_RANK.get(self.min_severity, 1)

    def on_event(self, ev: Event) -> None:
        if ev.kind == "alarm" and self._wants(ev.severity):
            self._on_alarm(ev)
        elif ev.kind == "clear":
            self._on_clear(ev)
        elif ev.kind == "ack":
            self._on_ack(ev)

    def _on_alarm(self, ev: Event) -> None:
        if ev.simulated or ev.data.get("quiet"):
            return
        alert_id = f"{ev.source}-{uuid.uuid4().hex[:8]}"
        msg = ev.data.get("message") or ev.what
        channels: list[tuple[str, int]] = []
        if self.ntfy is not None:
            channels.append(("ntfy", 2))
        channels.append(("pushover", 2))
        if ev.severity == "EMERGENCY":
            channels.append(("sms", 3))
        self.outbox.record_alert(alert_id, ev.source, ev.severity or "ALARM", msg, channels)
        if self.ntfy is not None:
            self.ntfy.on_event(ev)
        self.stats["alerts"] += 1

    def _on_clear(self, ev: Event) -> None:
        if ev.simulated:
            return
        cancelled = self.outbox.mark_cancelled(ev.source)
        if self.ntfy is not None:
            self.ntfy.on_clear(ev)
        if cancelled:
            log.info("escalation: cleared %s — cancelled %d pending deliveries", ev.source, cancelled)
        self.stats["clears"] += 1

    def _on_ack(self, ev: Event) -> None:
        rule = ev.source
        rows = self.outbox._conn.execute(
            "SELECT DISTINCT alert_id FROM outbox WHERE rule=? AND status IN ('pending', 'sending', 'sent')",
            (rule,)).fetchall()
        total = 0
        for (alert_id,) in rows:
            total += self.outbox.mark_acked(alert_id)
        if total:
            log.info("escalation: acked %s — marked %d deliveries acked", rule, total)
        self.stats["acks"] += 1

    def replay_pending(self) -> int:
        pending = self.outbox.pending_deliveries()
        if pending:
            log.info("escalation: %d pending deliveries from previous run", len(pending))
        return len(pending)

    def delivery_status(self, rule: str | None = None) -> dict:
        stats = self.outbox.stats()
        result = {"outbox": stats, "manager": dict(self.stats)}
        if rule:
            rows = self.outbox._conn.execute(
                "SELECT channel, status, COUNT(*) FROM outbox WHERE rule=? GROUP BY channel, status",
                (rule,)).fetchall()
            result["rule"] = {f"{ch}/{st}": ct for ch, st, ct in rows}
        return result
