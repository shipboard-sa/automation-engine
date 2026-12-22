"""
Purpose: Persistent delivery outbox.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: python -m pytest
"""
import tempfile
from pathlib import Path

from engine.adapters.delivery_outbox import DeliveryOutbox, OutboxRow


def _outbox(clock_val=0.0):
    tmp = tempfile.mktemp(suffix=".sqlite")
    t = [clock_val]
    ob = DeliveryOutbox(tmp, clock=lambda: t[0], backoff_base=10.0, backoff_max=300.0, max_attempts=3)
    return ob, t


class TestBasicLifecycle:
    def test_record_creates_rows(self):
        ob, t = _outbox()
        ids = ob.record_alert("a1", "WF-201", "EMERGENCY", "overheat",
                              [("ntfy", 2), ("pushover", 2), ("sms", 3)])
        assert len(ids) == 3
        pending = ob.pending_deliveries()
        assert len(pending) == 3
        assert all(isinstance(r, OutboxRow) for r in pending)
        ob.close()

    def test_send_lifecycle(self):
        ob, t = _outbox()
        ids = ob.record_alert("a1", "WF-201", "EMERGENCY", "test", [("ntfy", 2)])
        ob.mark_sending(ids[0])
        ob.mark_sent(ids[0])
        pending = ob.pending_deliveries()
        assert len(pending) == 0
        stats = ob.stats()
        assert stats.get("sent") == 1
        ob.close()

    def test_ack_marks_all(self):
        ob, t = _outbox()
        ob.record_alert("a1", "WF-201", "EMERGENCY", "test",
                        [("ntfy", 2), ("pushover", 2)])
        ob.mark_sent(1)
        count = ob.mark_acked("a1")
        assert count == 2
        ob.close()


class TestRetry:
    def test_fail_retries_with_backoff(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "ALARM", "test", [("ntfy", 2)])
        ob.mark_sending(1)
        ob.mark_failed(1, "timeout")
        pending = ob.pending_deliveries()
        assert len(pending) == 0
        t[0] = 100.0
        pending = ob.pending_deliveries()
        assert len(pending) == 1
        assert pending[0].last_error == "timeout"
        ob.close()

    def test_max_attempts_fails_permanently(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "ALARM", "test", [("ntfy", 2)])
        for i in range(3):
            ob.mark_sending(1)
            ob.mark_failed(1, f"error-{i}")
        stats = ob.stats()
        assert stats.get("failed") == 1
        pending = ob.pending_deliveries()
        assert len(pending) == 0
        ob.close()


class TestCancel:
    def test_cancel_on_clear(self):
        ob, t = _outbox()
        ob.record_alert("a1", "WF-201", "ALARM", "test",
                        [("ntfy", 2), ("pushover", 2)])
        count = ob.mark_cancelled("WF-201")
        assert count == 2
        pending = ob.pending_deliveries()
        assert len(pending) == 0
        ob.close()


class TestEscalation:
    def test_needs_escalation_when_unacked(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "EMERGENCY", "test", [("pushover", 2)])
        ob.mark_sent(1)
        assert ob.alert_needs_escalation("a1", 2) is True
        ob.mark_acked("a1")
        assert ob.alert_needs_escalation("a1", 2) is False
        ob.close()

    def test_unacked_alerts(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "EMERGENCY", "test", [("pushover", 2)])
        ob.mark_sent(1)
        t[0] = 10.0
        unacked = ob.unacked_alerts(5.0)
        assert len(unacked) == 1
        ob.close()


class TestCleanup:
    def test_cleanup_old_rows(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "ALARM", "old", [("ntfy", 2)])
        ob.mark_sent(1)
        t[0] = 40 * 86400
        removed = ob.cleanup(max_age_days=30)
        assert removed == 1
        ob.close()

    def test_cleanup_preserves_pending(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "ALARM", "pending", [("ntfy", 2)])
        t[0] = 40 * 86400
        removed = ob.cleanup(max_age_days=30)
        assert removed == 0
        ob.close()


class TestRecent:
    def test_recent_returns_ordered(self):
        ob, t = _outbox(0.0)
        ob.record_alert("a1", "WF-201", "ALARM", "first", [("ntfy", 2)])
        t[0] = 1.0
        ob.record_alert("a2", "WF-202", "NOTICE", "second", [("ntfy", 2)])
        rows = ob.recent(10)
        assert rows[0].alert_id == "a2"
        assert rows[1].alert_id == "a1"
        ob.close()
