"""
Purpose: The example configuration loads, runs, raises an alarm on a simulated input, and writes no real relay.
Version: v1 (2026-12-12) - first public release
Scope: STANDALONE UTILITY
Architecture: rules engine tests.
Invocation: python -m pytest
"""
from pathlib import Path

from engine.config import load
from engine.core import Engine

DATA = Path(__file__).resolve().parents[1] / "examples" / "runnable"


def test_example_loads_and_every_rule_is_dry_run():
    cfg = load(DATA)
    assert len(cfg.rules) == 3
    assert all(r["mode"] == "dry_run" for r in cfg.rules)


def test_engine_ticks_with_nothing_connected():
    eng = Engine(load(DATA))
    for i in range(1200):
        eng.tick(100.0 + i * 0.25)
    assert "mode" in eng.status(400.0)


def test_high_water_is_decided_but_dry_run():
    eng = Engine(load(DATA))
    t = 100.0
    events = []
    for i in range(40):
        now = t + i * 0.25
        eng.table.update("io.high_water", True, now)
        events += eng.tick(now).events
    decisions = [(d.rule, d.outcome) for d in eng.arbiter.audit]
    assert ("WF-101", "dry_run") in decisions
    assert not any(rule == "WF-201" for rule, _ in decisions)


def test_suspend_is_refused_until_a_password_is_configured(monkeypatch):
    from fastapi.testclient import TestClient

    from engine.api import make_app

    monkeypatch.delenv("ENGINE_SUSPEND_PASSWORD", raising=False)
    client = TestClient(make_app(Engine(load(DATA)), "token"))
    for guess in ("", "12345678"):
        assert client.post("/suspend", json={"password": guess}).status_code in (403, 422)
