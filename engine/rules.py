"""
Purpose: Rule rows and the per-rule state machine.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .conditions import Condition, Ctx, For, Latch, Rise, build, duration
from .signals import SignalTable

SEVERITIES = ("EMERGENCY", "ALARM", "NOTICE", "LOG")
_RULE_KEYS = {"id", "mode", "when", "if", "do", "inhibited_by", "clear", "override", "note", "purpose", "record"}
RECORD_LEVELS = ("handover", "log", "audit")


def default_record(severity: str | None, acts: bool) -> str:
    if severity in ("EMERGENCY", "ALARM"):
        return "handover"
    return "audit"
_DO_KEYS = {"alarm", "message", "set", "after_unacked", "inhibits", "notify"}
_PH = re.compile(r"\{(eta:)?([a-z_]+\.[A-Za-z0-9_.]+)(?::([^{}]*))?\}")


class State(Enum):
    IDLE = "idle"
    PENDING = "pending"
    ACTIVE = "active"
    ACKED = "acked"


@dataclass(frozen=True)
class Request:

    kind: str
    rule: str
    payload: dict
    simulated: bool = False


@dataclass
class Rule:
    id: str
    cond: Condition
    when: Condition | None
    severity: str | None
    message: Any
    sets: dict[str, bool]
    after_unacked: tuple[float, dict[str, bool]] | None
    inhibits: list[str]
    inhibited_by: list[str]
    clear: str
    mode: str
    state: State = State.IDLE
    active_since: float | None = None
    kill_fired: bool = False
    simulated: bool = False
    messages: list[Condition | None] = field(default_factory=list)
    purpose: str = ""
    record: str = "audit"
    rises: dict[str, Rise] = field(default_factory=dict)
    notify: list[str] = field(default_factory=list)
    reads: frozenset[str] = frozenset()
    last: Any = None

    def _pending(self) -> bool:
        return _any_pending(self.cond)


def _any_pending(c: Condition) -> bool:
    if isinstance(c, For) and c.pending:
        return True
    if isinstance(c, Latch):
        return not c.latched and _any_pending(c.set_)
    for part in getattr(c, "parts", []) or ([getattr(c, "part")] if hasattr(c, "part") else []):
        if _any_pending(part):
            return True
    return False


def _walk(c: Condition | None):
    if c is None:
        return
    yield c
    for part in getattr(c, "parts", None) or ([c.part] if hasattr(c, "part") else []):
        yield from _walk(part)


def _texts(msg: Any) -> list[str]:
    if isinstance(msg, dict):
        return [str(o.get("text", "")) for o in msg["choose"]]
    return [msg] if isinstance(msg, str) else []


def _check_placeholders(rid: str, msg: Any, known: set[str], rises: dict[str, Rise]) -> None:
    for text in _texts(msg):
        for m in _PH.finditer(text):
            eta, sig, opt = m.groups()
            if sig not in known:
                raise ValueError(f"{rid}: message placeholder {m.group(0)}: unknown signal {sig}")
            if eta:
                try:
                    float(opt)
                except (TypeError, ValueError):
                    raise ValueError(f"{rid}: {m.group(0)} needs a target number, e.g. {{eta:{sig}:100}}") from None
                if sig not in rises:
                    raise ValueError(f"{rid}: {m.group(0)} needs a rise: / fall: on {sig} in the same rule (the rate)")
            elif opt:
                try:
                    format(1.0, opt)
                except ValueError:
                    raise ValueError(f"{rid}: {m.group(0)}: bad number format {opt!r}") from None


def _eta(v: float, target: float, rise: Rise) -> str:
    if (v <= target) if rise.falling else (v >= target):
        return "now"
    rate = rise.rate()
    if not rate:
        return "? min"
    minutes = abs(target - v) / rate / 60
    if minutes < 1:
        return "under a minute"
    return f"~{round(minutes)} min" if minutes < 90 else f"~{minutes / 60:.1f} h"


def _value(v: Any, spec: str | None) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    if spec:
        return format(float(v), spec)
    return f"{float(v):.1f}".rstrip("0").rstrip(".")


def _setmap(raw: Any, where: str) -> dict[str, bool]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{where}: set needs {{io.<function>: on/off}}")
    out = {}
    for k, v in raw.items():
        if not str(k).startswith("io."):
            raise ValueError(f"{where}: set target {k!r} must be io.<function>")
        if v not in ("on", "off", True, False):
            raise ValueError(f"{where}: set {k} must be on/off")
        out[str(k)[3:]] = v in ("on", True)
    return out


def parse_rule(row: dict, known_signals: set[str]) -> Rule:
    if not isinstance(row, dict) or "id" not in row or "if" not in row or "do" not in row:
        raise ValueError(f"rule needs id, if, do: {row!r}")
    rid = str(row["id"])
    extra = set(row) - _RULE_KEYS
    if extra:
        raise ValueError(f"{rid}: unknown key(s) {sorted(extra)}")
    do = row["do"]
    if not isinstance(do, dict) or set(do) - _DO_KEYS:
        raise ValueError(f"{rid}: do: unknown key(s) {sorted(set(do) - _DO_KEYS) if isinstance(do, dict) else do}")
    sev = None
    if "alarm" in do:
        sev = (do["alarm"] or {}).get("severity")
        if sev not in SEVERITIES:
            raise ValueError(f"{rid}: alarm severity must be one of {SEVERITIES}")
    mode = row.get("mode", "dry_run")
    if mode not in ("dry_run", "live"):
        raise ValueError(f"{rid}: mode must be dry_run or live")
    clear = row.get("clear", "auto")
    if clear not in ("auto", "manual"):
        raise ValueError(f"{rid}: clear must be auto or manual")
    purpose = row.get("purpose", "")
    if not isinstance(purpose, str):
        raise ValueError(f"{rid}: purpose must be one line of text")
    record = row.get("record")
    if record is not None and record not in RECORD_LEVELS:
        raise ValueError(f"{rid}: record must be one of {RECORD_LEVELS}")
    notify = do.get("notify") or []
    if not isinstance(notify, list) or not all(isinstance(n, str) and n for n in notify):
        raise ValueError(f"{rid}: notify must be a list of recipient names, e.g. [crew]")
    if notify and "alarm" not in do:
        raise ValueError(f"{rid}: notify needs an alarm (it says who the alarm's phone push goes to)")
    au = None
    if "after_unacked" in do:
        a = do["after_unacked"]
        if not isinstance(a, dict) or set(a) != {"in", "do"} or set(a["do"] or {}) != {"set"}:
            raise ValueError(f"{rid}: after_unacked needs {{in: <duration>, do: {{set: ...}}}}")
        au = (duration(a["in"]), _setmap(a["do"]["set"], rid))
    msg = do.get("message")
    msg_conds: list[Condition | None] = []
    if isinstance(msg, dict):
        if set(msg) != {"choose"} or not isinstance(msg["choose"], list):
            raise ValueError(f"{rid}: message is text or {{choose: [...]}}")
        for opt in msg["choose"]:
            msg_conds.append(build(opt["if"], known_signals) if "if" in opt else None)
    cond = build(row["if"], known_signals)
    when = build(row["when"], known_signals) if "when" in row else None
    rises: dict[str, Rise] = {}
    for top in (cond, when, *msg_conds):
        for c in _walk(top):
            if isinstance(c, Rise):
                rises.setdefault(c.signal, c)
    _check_placeholders(rid, msg, known_signals, rises)
    reads: set[str] = set()
    for top in (cond, when, *msg_conds):
        if top is not None:
            reads |= set(top.signals())
    for text in _texts(msg):
        reads |= {m.group(2) for m in _PH.finditer(text)}
    return Rule(
        id=rid,
        cond=cond,
        when=when,
        severity=sev,
        message=msg,
        sets=_setmap(do["set"], rid) if "set" in do else {},
        after_unacked=au,
        inhibits=list(do.get("inhibits", [])),
        inhibited_by=list(row.get("inhibited_by", [])),
        clear=clear,
        mode=mode,
        messages=msg_conds,
        purpose=purpose.strip(),
        record=record or default_record(sev, bool(do.get("set") or do.get("after_unacked"))),
        rises=rises,
        notify=list(notify),
        reads=frozenset(reads),
    )


class RuleSet:

    def __init__(self, rows: list[dict], known_signals: set[str]):
        self.rules: dict[str, Rule] = {}
        self.rows: dict[str, dict] = {}
        self.told: set[str] = set()
        for row in rows:
            r = parse_rule(row, known_signals)
            if r.id in self.rules:
                raise ValueError(f"duplicate rule id {r.id}")
            self.rules[r.id] = r
            self.rows[r.id] = copy.deepcopy(row)
        ids = set(self.rules)
        for r in self.rules.values():
            for ref in r.inhibited_by + [i for i in r.inhibits if not i.startswith("io.")]:
                if ref not in ids:
                    raise ValueError(f"{r.id}: references unknown rule {ref}")

    def changed_vs(self, old: "RuleSet") -> set[str]:
        return {rid for rid, row in old.rows.items() if self.rows.get(rid) != row}

    def adopt(self, old: "RuleSet") -> None:
        self.told = set(old.told)
        for rid, row in old.rows.items():
            if self.rows.get(rid) == row:
                self.rules[rid] = old.rules[rid]

    def mark_told(self, rid: str, severity: str) -> None:
        if severity != "EMERGENCY":
            self.told.add(f"{rid}|{severity}")

    def forget_told(self, rid: str) -> None:
        self.told -= {k for k in self.told if k.rsplit("|", 1)[0] == rid}

    def active_ids(self) -> frozenset[str]:
        return frozenset(r.id for r in self.rules.values() if r.state in (State.ACTIVE, State.ACKED))

    def _blockers(self, real_only: bool) -> frozenset[str]:
        act = self.active_ids()
        return frozenset(a for a in act if not self.rules[a].simulated) if real_only else act

    def inhibited_rules(self, real_only: bool = False) -> set[str]:
        active = self._blockers(real_only)
        out = {i for a in active for i in self.rules[a].inhibits if not i.startswith("io.")}
        out |= {r.id for r in self.rules.values() if set(r.inhibited_by) & active}
        return out

    def inhibited_functions(self, real_only: bool = False) -> set[str]:
        return {i[3:] for a in self._blockers(real_only) for i in self.rules[a].inhibits if i.startswith("io.")}

    def ack_all(self) -> list[str]:
        acked = [r.id for r in self.rules.values() if r.state is State.ACTIVE and r.severity]
        for rid in acked:
            self.rules[rid].state = State.ACKED
        return acked

    def claim(self, rid: str, function: str) -> bool | None:
        r = self.rules[rid]
        if r.state not in (State.ACTIVE, State.ACKED):
            return None
        if r.kill_fired and r.after_unacked and function in r.after_unacked[1]:
            return r.after_unacked[1][function]
        return r.sets.get(function)

    def reset(self, rid: str, what: str = "reset by human") -> list[Request]:
        r = self.rules[rid]
        if r.state not in (State.ACTIVE, State.ACKED):
            return []
        out = self._on_clear(r)
        if r.after_unacked:
            out[-1:-1] = [Request("release", r.id, {"function": f}, r.simulated)
                          for f in r.after_unacked[1] if f not in r.sets]
        out[-1] = Request("event", r.id, {"what": what}, r.simulated)
        r.state, r.active_since, r.kill_fired = State.IDLE, None, False
        return out

    def reset_refusal(self, rid: str, allow_unknown: bool = False) -> str | None:
        r = self.rules[rid]
        if r.state not in (State.ACTIVE, State.ACKED):
            return f"{rid} is not active - nothing to reset"
        if r.last is True:
            return f"{rid} input still active - clear the cause first"
        if r.last is not False and not allow_unknown:
            return f"{rid} input cannot be read - check it by hand"
        return None

    def tick(self, table: SignalTable, now: float, skip: frozenset[str] = frozenset()) -> list[Request]:
        act = self.active_ids()
        ctx = Ctx(table, now, act, frozenset(a for a in act if self.rules[a].simulated))
        reqs: list[Request] = []
        for r in self.rules.values():
            if r.id in skip:
                continue
            for mc in r.messages:
                if mc is not None:
                    mc.evaluate(ctx)
            armed = r.when is None or r.when.evaluate(ctx).met
            res = r.cond.evaluate(ctx) if armed else None
            met = bool(res and res.met)
            r.last = res.value if res is not None else False
            if r.state in (State.IDLE, State.PENDING):
                if met:
                    r.state, r.active_since, r.kill_fired = State.ACTIVE, now, False
                    r.simulated = res.simulated
                    reqs += self._on_activate(r, ctx)
                else:
                    r.state = State.PENDING if armed and r._pending() else State.IDLE
                    if res is not None and res.value is False and not r._pending():
                        self.forget_told(r.id)
            else:
                if not met and r.clear == "auto":
                    reqs += self._on_clear(r)
                    if res is not None and res.value is False:
                        self.forget_told(r.id)
                    r.state, r.active_since = State.IDLE, None
                elif (r.state is State.ACTIVE and r.after_unacked and not r.kill_fired
                      and now - r.active_since >= r.after_unacked[0]):
                    r.kill_fired = True
                    reqs += [Request("set", r.id, {"function": f, "on": v, "escalate": True}, r.simulated)
                             for f, v in r.after_unacked[1].items()]
        return reqs

    def _message(self, r: Rule, ctx: Ctx) -> str | None:
        if not isinstance(r.message, dict):
            return self._render(r, r.message, ctx)
        for opt, cond in zip(r.message["choose"], r.messages):
            if cond is None or cond.evaluate(ctx).met:
                return self._render(r, opt["text"], ctx)
        return None

    @staticmethod
    def _render(r: Rule, text: str | None, ctx: Ctx) -> str | None:
        if not text or "{" not in text:
            return text

        def sub(m: re.Match) -> str:
            eta, sig, opt = m.groups()
            v = ctx.table.read(sig, ctx.now)
            if not v.known:
                return "?"
            if eta:
                return _eta(float(v.value), float(opt), r.rises[sig])
            return _value(v.value, opt)
        return _PH.sub(sub, text)

    def _on_activate(self, r: Rule, ctx: Ctx) -> list[Request]:
        out = []
        if r.severity:
            out.append(Request("alarm", r.id, {"severity": r.severity, "message": self._message(r, ctx), "notify": r.notify},
                               r.simulated))
        out += [Request("set", r.id, {"function": f, "on": v}, r.simulated) for f, v in r.sets.items()]
        out.append(Request("event", r.id, {"what": "activated"}, r.simulated))
        return out

    def _on_clear(self, r: Rule) -> list[Request]:
        out = []
        if r.severity:
            out.append(Request("clear", r.id, {}, r.simulated))
        out += [Request("release", r.id, {"function": f}, r.simulated) for f in r.sets]
        out.append(Request("event", r.id, {"what": "cleared"}, r.simulated))
        return out
