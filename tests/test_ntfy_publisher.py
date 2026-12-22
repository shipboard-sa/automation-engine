"""
Purpose: ntfy backup alerts.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: python -m pytest
"""
import asyncio
import json
from unittest.mock import MagicMock

from engine.adapters.ntfy_publisher import NtfyPublisher
from engine.core import Event


def _ev(rule="WF-201-KILL", severity="EMERGENCY", kind="alarm", msg="Engine overheat!",
        simulated=False, data=None):
    return Event(time=100.0, source=rule, what=msg, simulated=simulated,
                 kind=kind, severity=severity, data=data or {"message": msg})


def _pub(dry_run=True, topic="test-topic"):
    return NtfyPublisher("http://localhost:8090", topic, dry_run=dry_run,
                         clock=lambda: 0.0)


class TestFiltering:
    def test_alarm_queued(self):
        p = _pub()
        p.on_event(_ev())
        assert len(p.jobs) == 1
        assert p.jobs[0].priority == 5

    def test_alarm_severity(self):
        p = _pub()
        p.on_event(_ev(severity="ALARM"))
        assert p.jobs[0].priority == 4

    def test_notice_queued(self):
        p = _pub()
        p.on_event(_ev(severity="NOTICE"))
        assert len(p.jobs) == 1
        assert p.jobs[0].priority == 3

    def test_log_skipped(self):
        p = _pub()
        p.on_event(_ev(severity="LOG"))
        assert len(p.jobs) == 0

    def test_below_min_severity_skipped(self):
        p = NtfyPublisher("http://localhost:8090", "t", dry_run=True,
                          min_severity="ALARM", clock=lambda: 0.0)
        p.on_event(_ev(severity="NOTICE"))
        assert len(p.jobs) == 0

    def test_simulated_skipped(self):
        p = _pub()
        p.on_event(_ev(simulated=True))
        assert len(p.jobs) == 0
        assert p.stats["skipped_sim"] == 1

    def test_no_topic_skipped(self):
        p = _pub(topic="")
        p.on_event(_ev())
        assert len(p.jobs) == 0

    def test_clear_kind_ignored(self):
        p = _pub()
        p.on_event(_ev(kind="clear"))
        assert len(p.jobs) == 0

    def test_on_clear_sends_low_priority(self):
        p = _pub()
        p.on_clear(_ev(severity="EMERGENCY"))
        assert len(p.jobs) == 1
        assert p.jobs[0].priority == 2


class TestDryRun:
    def test_dry_run_drains(self):
        p = _pub(dry_run=True)
        p.on_event(_ev())
        assert len(p.jobs) == 1
        asyncio.run(p.step())
        assert len(p.jobs) == 0
        assert p.stats["dry_run"] == 1

    def test_dry_run_audit(self):
        p = _pub(dry_run=True)
        audit = MagicMock()
        p.audit = audit
        p.on_event(_ev())
        asyncio.run(p.step())
        assert audit.call_count == 2


class TestPublish:
    def test_success(self):
        p = _pub(dry_run=False)
        sent = []

        def fake_publish(job):
            sent.append(job)
            return {"id": "abc123"}

        p._publish = fake_publish
        p.on_event(_ev())
        asyncio.run(p.step())
        assert len(p.jobs) == 0
        assert p.stats["sent"] == 1
        assert len(sent) == 1

    def test_server_error_retries(self):
        p = _pub(dry_run=False)
        clock_val = [0.0]
        p.clock = lambda: clock_val[0]
        calls = []

        def fake_publish(job):
            calls.append(1)
            return {"error": True, "http": 500}

        p._publish = fake_publish
        p.on_event(_ev())
        asyncio.run(p.step())
        assert len(p.jobs) == 1
        assert p.jobs[0].attempts == 1
        assert p.jobs[0].next_try > 0

    def test_client_error_drops(self):
        p = _pub(dry_run=False)

        def fake_publish(job):
            return {"error": True, "http": 400}

        p._publish = fake_publish
        p.on_event(_ev())
        asyncio.run(p.step())
        assert len(p.jobs) == 0
        assert p.stats["failed"] == 1


class TestTitle:
    def test_title_format(self):
        p = _pub()
        p.on_event(_ev(rule="WF-201-KILL", severity="EMERGENCY"))
        assert "EMERGENCY WF-201-KILL" in p.jobs[0].title
        assert "Boat" in p.jobs[0].title
