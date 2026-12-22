"""
Purpose: Work out which simulated values would make a rule fire (rule test button).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .signals import SILENT
from .conditions import (All, Any_, Condition, For, In, Is, Latch, Not, Rise, RuleActive, Stale, Starts, _Threshold)


@dataclass
class Plan:
    values: dict[str, Any] = field(default_factory=dict)
    hold_s: float = 0.0
    cannot: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    needs_live: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.cannot

    def as_dict(self) -> dict:
        return {"ok": self.ok, "values": self.values, "hold_s": self.hold_s, "cannot": self.cannot, "notes": self.notes,
                "needs_live": self.needs_live}


def _margin(level: float) -> float:
    return max(1.0, abs(level) * 0.03)


def _set(p: Plan, sig: str, v: Any) -> None:
    if sig in p.values and p.values[sig] != v:
        p.cannot.append(f"{sig} would need both {p.values[sig]!r} and {v!r}")
        return
    p.values[sig] = v


def _make(c: Condition, want: bool, p: Plan, rules, depth: int) -> None:
    if isinstance(c, For):
        _make(c.part, want, p, rules, depth)
        if want:
            p.hold_s = max(p.hold_s, c.seconds)
    elif isinstance(c, Is):
        if want:
            _set(p, c.signal, c.expected)
        elif isinstance(c.expected, bool):
            _set(p, c.signal, not c.expected)
        elif isinstance(c.expected, (int, float)):
            _set(p, c.signal, c.expected + 1)
        else:
            p.cannot.append(f"{c.signal}: needs any value other than {c.expected!r}")
    elif isinstance(c, In):
        if want:
            _set(p, c.signal, c.values[0])
        else:
            p.cannot.append(f"{c.signal}: needs a value outside {c.values}")
    elif isinstance(c, _Threshold):
        up = c.rising == want
        lvl = c.level if want else c.clear_at
        _set(p, c.signal, round(lvl + _margin(lvl), 3) if up else round(lvl - _margin(lvl), 3))
    elif isinstance(c, All):
        if want:
            for part in c.parts:
                _make(part, True, p, rules, depth)
        else:
            free = [x for x in c.parts if not (_sigs(x) & set(p.values))] or c.parts
            _make(free[0], False, p, rules, depth)
    elif isinstance(c, Any_):
        if want:
            for part in c.parts:
                trial = Plan(dict(p.values), p.hold_s)
                _make(part, True, trial, rules, depth)
                if trial.ok:
                    p.values, p.hold_s, p.notes = trial.values, trial.hold_s, p.notes + trial.notes
                    return
            p.cannot.append("no branch of an 'any' can be faked with fixed values")
        else:
            for part in c.parts:
                _make(part, False, p, rules, depth)
    elif isinstance(c, Not):
        _make(c.part, not want, p, rules, depth)
    elif isinstance(c, Latch):
        _make(c.set_, want, p, rules, depth)
    elif isinstance(c, RuleActive):
        if not want:
            p.notes.append(f"assumes rule {c.rule_id} is not active")
            return
        if depth >= 3 or c.rule_id not in rules.rules:
            p.cannot.append(f"needs rule {c.rule_id} active")
            return
        p.notes.append(f"also triggers {c.rule_id} (this rule needs it active)")
        _plan_rule(rules.rules[c.rule_id], p, rules, depth + 1)
    elif isinstance(c, (Rise, Starts)):
        what = "a pump cycling on / off" if isinstance(c, Starts) else "a value changing over time"
        p.cannot.append(f"{c.signal}: needs {what} - not a fixed test value")
    elif isinstance(c, Stale):
        if want:
            _set(p, c.signal, SILENT)
        elif c.signal not in p.needs_live:
            p.needs_live.append(c.signal)
    else:
        p.cannot.append(f"cannot plan a {type(c).__name__} condition")


def _sigs(c: Condition) -> set[str]:
    try:
        return set(c.signals())
    except NotImplementedError:
        return set()


def _plan_rule(r, p: Plan, rules, depth: int) -> None:
    gate = 0.0
    if r.when is not None:
        _make(r.when, True, p, rules, depth)
        gate, p.hold_s = p.hold_s, 0.0
    _make(r.cond, True, p, rules, depth)
    p.hold_s += gate


def plan_for(rule_id: str, rules) -> Plan:
    p = Plan()
    _plan_rule(rules.rules[rule_id], p, rules, 0)
    return p
