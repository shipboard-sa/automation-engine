"""
Purpose: The one gate for every output: circuit class and state, read-only modules, lockouts, dry-run, audit.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from . import wallclock
from .rules import Request, RuleSet

SETTABLE = ("ASSIST", "PROTECT")
AUDIT_TAIL = 5000


@dataclass(frozen=True)
class Decision:
    time: float
    rule: str
    kind: str
    payload: dict
    outcome: str
    reason: str
    simulated: bool
    ts: float = field(default_factory=wallclock.now)


@dataclass
class IoPolicy:

    klass: dict[str, str]
    module: dict[str, str]
    ch: dict[str, str] = field(default_factory=dict)
    read_only_modules: set[str] = field(default_factory=set)
    state: dict[str, str] = field(default_factory=dict)
    no_test: set[str] = field(default_factory=set)

    @classmethod
    def from_io_master(cls, data: dict, read_only_modules: set[str] | None = None) -> "IoPolicy":
        klass, module, ch, state, no_test = {}, {}, {}, {}, set()
        for row in data.get("relays", []):
            if row.get("function") == "spare":
                continue
            klass[row["function"]] = row.get("class", "")
            if row.get("no_test"):
                no_test.add(row["function"])
            ch_str = str(row["ch"])
            module[row["function"]] = ch_str.split("-")[0]
            ch[row["function"]] = ch_str
        for row in data.get("relays", []) + data.get("inputs", []):
            if row.get("function") and row["function"] != "spare":
                state[row["function"]] = row.get("state", "unverified")
        return cls(klass, module, ch, set(read_only_modules or ()), state, no_test)

    def test_blocked(self, function: str) -> str:
        if self.klass.get(function) == "PROTECT":
            return "simulated (test) input never drives a PROTECT relay live (D-045/D-111)"
        if function in self.no_test:
            return f"simulated (test) input never drives io.{function} live (io_master no_test, D-111)"
        return ""

    def circuit(self, function: str) -> str:
        return self.state.get(function, "unverified")


class Arbiter:
    def __init__(self, policy: IoPolicy, builtin_outputs: dict[str, set[str]] | None = None):
        self.policy = policy
        self.builtin_outputs: dict[str, set[str]] = dict(builtin_outputs or {})
        self.owners: dict[str, tuple[str, bool]] = {}
        self.claims: dict[str, set[str]] = {}
        self.audit: deque[Decision] = deque(maxlen=AUDIT_TAIL)
        self.sink = None

    def validate(self, rules: RuleSet) -> None:
        for f, owners in self.builtin_outputs.items():
            if f not in self.policy.klass:
                raise ValueError(f"built-in {'+'.join(sorted(owners))}: output io.{f} is not in io_master")
        for r in rules.rules.values():
            targets = set(r.sets) | set(r.after_unacked[1] if r.after_unacked else {})
            for f in targets:
                if f in self.builtin_outputs:
                    raise ValueError(f"{r.id}: io.{f} belongs to the {'+'.join(sorted(self.builtin_outputs[f]))} built-in")
                k = self.policy.klass.get(f)
                if k not in SETTABLE:
                    raise ValueError(f"{r.id}: io.{f} is not settable (class {k or 'unknown'})")
                if k == "PROTECT" and r.clear != "manual":
                    raise ValueError(f"{r.id}: drives PROTECT io.{f} so it needs clear: manual")
                if r.mode == "live" and self.policy.circuit(f) != "live":
                    raise ValueError(f"{r.id}: live rule drives io.{f}, which is {self.policy.circuit(f)} "
                                     f"- a circuit must be live first (D-107)")
            if r.mode == "live":
                for s in _io_inputs(r):
                    if s in self.policy.state and self.policy.circuit(s) != "live":
                        raise ValueError(f"{r.id}: live rule reads io.{s}, which is {self.policy.circuit(s)} "
                                         f"- a circuit must be live first (D-107)")
            for i in r.inhibits:
                if i.startswith("io.") and i[3:] not in self.policy.klass:
                    raise ValueError(f"{r.id}: inhibits unknown io function {i}")

    def decide(self, requests: list[Request], rules: RuleSet, now: float) -> list[Request]:
        executed: list[Request] = []
        blocked = {True: (rules.inhibited_rules(), rules.inhibited_functions()),
                   False: (rules.inhibited_rules(True), rules.inhibited_functions(True))}
        for q in requests:
            outcome, reason = self._judge(q, rules, now, *blocked[bool(q.simulated)])
            self._record(Decision(now, q.rule, q.kind, q.payload, outcome, reason, q.simulated))
            if outcome == "executed":
                executed.append(q)
        return executed

    def _judge(self, q: Request, rules: RuleSet, now: float, blocked_rules: set[str],
               blocked_funcs: set[str]) -> tuple[str, str]:
        rule = rules.rules[q.rule]
        dry = rule.mode == "dry_run"
        if q.kind in ("alarm", "clear", "event"):
            return ("dry_run", "rule in dry_run") if dry else ("executed", "")
        f = q.payload["function"]
        if q.kind == "release":
            owner = self.owners.get(f)
            if not owner or owner[0] != q.rule:
                return "refused", "not the owner"
            if dry:
                return "dry_run", "rule in dry_run"
            heir = self.handover(f, q.rule, rules, now, q.simulated)
            if heir:
                return "refused", f"io.{f} kept {'ON' if owner[1] else 'OFF'}: still wanted by {heir}"
            del self.owners[f]
            return "executed", ""
        k = self.policy.klass.get(f)
        if k not in SETTABLE:
            return "refused", f"io.{f} not settable (class {k or 'unknown'})"
        if self.policy.module.get(f) in self.policy.read_only_modules:
            return "refused", f"module {self.policy.module[f]} is read-only"
        if q.rule in blocked_rules:
            return "refused", "rule inhibited by an active lockout"
        if f in blocked_funcs:
            return "refused", f"io.{f} inhibited by an active lockout"
        if dry:
            return "dry_run", "rule in dry_run"
        if self.policy.circuit(f) != "live":
            return "refused", f"io.{f} is {self.policy.circuit(f)}, not live (D-107)"
        if q.simulated and (why := self.policy.test_blocked(f)):
            return "dry_run", why
        owner = self.owners.get(f)
        if owner and owner[0] != q.rule and owner[1] != q.payload["on"]:
            if owner[0].startswith("crew:"):
                return "refused", f"io.{f} held by crew (manual override)"
            if _rank_of(rules, q.rule, self.policy) <= _rank_of(rules, owner[0], self.policy):
                return "refused", f"io.{f} held by {owner[0]}"
        self.owners[f] = (q.rule, q.payload["on"])
        return "executed", ""

    def handover(self, function: str, from_rule: str, rules: RuleSet, now: float,
                 simulated: bool = False) -> str | None:
        owner = self.owners.get(function)
        if owner is None or owner[0] != from_rule:
            return None
        if function in rules.inhibited_functions(not simulated):
            return None
        blocked = rules.inhibited_rules(not simulated)
        heirs = [r.id for r in rules.rules.values()
                 if r.id != from_rule and r.mode == "live" and r.id not in blocked
                 and (simulated or not r.simulated) and rules.claim(r.id, function) == owner[1]]
        if not heirs:
            return None
        heir = max(heirs, key=lambda rid: _rank_of(rules, rid, self.policy))
        self.owners[function] = (heir, owner[1])
        self._record(Decision(now, heir, "set", {"function": function, "on": owner[1], "handover_from": from_rule},
                              "executed", f"kept: claim taken over from {from_rule}", simulated))
        return heir

    def _record(self, d: Decision, quiet: bool = False) -> None:
        if quiet and d.outcome != "refused":
            return
        self.audit.append(d)
        if self.sink:
            self.sink(d)

    def builtin_set(self, builtin: str, function: str, on: bool, now: float,
                    simulated: bool = False, quiet: bool = False, hold: str = "") -> bool:
        payload = {"function": function, "on": on}
        claims = self.claims.setdefault(function, set())
        if not on:
            claims.discard(builtin)
        if hold:
            outcome, reason = "refused", hold
        elif builtin not in self.builtin_outputs.get(function, set()):
            outcome, reason = "refused", f"io.{function} is not owned by {builtin}"
        elif self.policy.module.get(function) in self.policy.read_only_modules:
            outcome, reason = "refused", f"module {self.policy.module[function]} is read-only"
        elif self.policy.circuit(function) != "live":
            outcome, reason = "dry_run", f"io.{function} is {self.policy.circuit(function)}, not live (D-107)"
        elif simulated and on and self.policy.test_blocked(function):
            outcome, reason = "dry_run", self.policy.test_blocked(function)
        elif not on and claims:
            outcome = "refused"
            reason = f"io.{function} stays ON: still wanted by {', '.join(f'builtin:{b}' for b in sorted(claims))}"
            self.owners[function] = (f"builtin:{min(claims)}", True)
        else:
            outcome, reason = "executed", ""
            self.owners[function] = (f"builtin:{builtin}", on)
            if on and not simulated:
                claims.add(builtin)
        self._record(Decision(now, f"builtin:{builtin}", "set", payload, outcome, reason, simulated), quiet)
        return outcome == "executed"

    def crew_set(self, function: str, on: bool, now: float, by: str = "") -> tuple[bool, str]:
        payload = {"function": function, "on": on}
        if function not in self.policy.klass:
            outcome, reason = "refused", f"io.{function} not in io_master"
        elif self.policy.klass[function] not in SETTABLE:
            outcome, reason = "refused", f"io.{function} is {self.policy.klass[function]}, not settable"
        elif self.policy.module.get(function) in self.policy.read_only_modules:
            outcome, reason = "refused", f"module {self.policy.module[function]} is read-only"
        elif self.policy.circuit(function) != "live":
            outcome, reason = "refused", f"io.{function} is {self.policy.circuit(function)}, not live"
        else:
            outcome, reason = "executed", ""
            if on:
                self.owners[function] = (f"crew:{by}", on)
            else:
                self.owners.pop(function, None)
        self._record(Decision(now, f"crew:{by}", "crew_set", payload, outcome, reason, False))
        return outcome == "executed", reason

    def relay_test_set(self, function: str, on: bool, now: float, by: str = "",
                       probe: bool = False) -> tuple[bool, str]:
        payload = {"function": function, "on": on, "probe": probe}
        if function not in self.policy.klass:
            outcome, reason = "refused", f"io.{function} not in io_master"
        elif self.policy.klass[function] not in SETTABLE:
            outcome, reason = "refused", f"io.{function} is {self.policy.klass[function]}, not settable"
        elif self.policy.module.get(function) in self.policy.read_only_modules:
            outcome, reason = "refused", f"module {self.policy.module[function]} is read-only"
        elif function in self.policy.no_test:
            outcome, reason = "refused", f"io.{function} is no_test (use 'probe relay' with someone at the helm)"
        elif self.policy.circuit(function) != "live":
            circ = self.policy.circuit(function)
            if probe and circ in ("unverified", "verified"):
                outcome, reason = "executed", ""
                if on:
                    self.owners[function] = (f"probe:{by}", on)
                else:
                    self.owners.pop(function, None)
            else:
                outcome, reason = "refused", f"io.{function} is {circ}, not live"
        else:
            outcome, reason = "executed", ""
            if on:
                self.owners[function] = (f"api:{by}", on)
            else:
                self.owners.pop(function, None)
        self._record(Decision(now, f"api:{by}", "relay_test", payload, outcome, reason, False))
        return outcome == "executed", reason


def _io_inputs(r) -> set[str]:
    names = set(r.cond.signals())
    if r.when is not None:
        names |= r.when.signals()
    for m in r.messages:
        if m is not None:
            names |= m.signals()
    return {n[3:] for n in names if n.startswith("io.")}


def _rank_of(rules: RuleSet, rid: str, policy: IoPolicy) -> int:
    r = rules.rules.get(rid)
    if r is None:
        return 0
    if r.inhibits:
        return 3
    drives_protect = any(policy.klass.get(x) == "PROTECT"
                         for x in set(r.sets) | set(r.after_unacked[1] if r.after_unacked else {}))
    return 2 if drives_protect else 1
