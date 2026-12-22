"""
Purpose: Signal table tests.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: python -m pytest
"""
import pytest

from engine.signals import UNKNOWN, SignalTable


def table():
    t = SignalTable()
    t.define("io.yanmar_raw_water_flow", max_age=2)
    t.define("sk.yanmar_rpm", max_age=5)
    return t


def test_never_read_is_unknown():
    r = table().read("sk.yanmar_rpm", now=100)
    assert r.value is UNKNOWN and not r.known and r.age is None


def test_fresh_reading_is_known():
    t = table()
    t.update("sk.yanmar_rpm", 1200, now=100, source="signalk")
    r = t.read("sk.yanmar_rpm", now=103)
    assert r.value == 1200 and r.known and r.age == 3 and not r.simulated


def test_stale_reading_becomes_unknown():
    t = table()
    t.update("sk.yanmar_rpm", 1200, now=100)
    assert t.read("sk.yanmar_rpm", now=106).value is UNKNOWN
    assert t.stale(now=106) == ["io.yanmar_raw_water_flow", "sk.yanmar_rpm"]


def test_null_value_is_unknown():
    t = table()
    t.update("sk.yanmar_rpm", None, now=100)
    r = t.read("sk.yanmar_rpm", now=101)
    assert r.value is UNKNOWN and not r.known and r.age == 1
    assert "sk.yanmar_rpm" in t.stale(now=101)


def test_latest_value_wins():
    t = table()
    t.update("sk.yanmar_rpm", 800, now=100)
    t.update("sk.yanmar_rpm", 1500, now=100.1)
    assert t.read("sk.yanmar_rpm", now=100.2).value == 1500


def test_undeclared_signal_is_rejected():
    with pytest.raises(KeyError, match="undeclared signal"):
        table().update("sk.typo", 1, now=0)


def test_unknown_has_no_truth_value():
    with pytest.raises(TypeError):
        bool(UNKNOWN)


def test_simulation_overrides_and_is_tagged():
    t = table()
    t.update("io.yanmar_raw_water_flow", True, now=100)
    t.simulate("io.yanmar_raw_water_flow", False, now=100, duration=60, by="crew")
    r = t.read("io.yanmar_raw_water_flow", now=130)
    assert r.value is False and r.simulated


def test_simulation_expires_back_to_real_value():
    t = table()
    t.simulate("sk.yanmar_rpm", 900, now=100, duration=10)
    t.update("sk.yanmar_rpm", 1200, now=109)
    assert t.read("sk.yanmar_rpm", now=111).value == 1200
    assert not t.read("sk.yanmar_rpm", now=111).simulated


def test_bad_definitions_rejected():
    t = SignalTable()
    with pytest.raises(ValueError):
        t.define("x", max_age=0)
    t.define("x", max_age=1)
    with pytest.raises(ValueError):
        t.simulate("x", 1, now=0, duration=0)
