"""
Purpose: Condition primitives, three-valued logic (UNKNOWN is never met) and the rule condition parser.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from .signals import UNKNOWN, SignalTable


@dataclass(frozen=True)
class Ctx:
    table: SignalTable
    now: float
    active: frozenset[str] = frozenset()
    sim_active: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Result:

    value: Any
    simulated: bool = False

    @property
    def met(self) -> bool:
        return self.value is True


class Condition:
    def evaluate(self, ctx: Ctx) -> Result:
        raise NotImplementedError

    def signals(self) -> set[str]:
        raise NotImplementedError


class Is(Condition):
    def __init__(self, signal: str, expected: Any):
        self.signal, self.expected = signal, expected

    def evaluate(self, ctx: Ctx) -> Result:
        r = ctx.table.read(self.signal, ctx.now)
        if not r.known:
            return Result(UNKNOWN, r.simulated)
        return Result(r.value == self.expected, r.simulated)

    def signals(self) -> set[str]:
        return {self.signal}


class In(Condition):

    def __init__(self, signal: str, values: list):
        self.signal, self.values = signal, list(values)

    def evaluate(self, ctx: Ctx) -> Result:
        r = ctx.table.read(self.signal, ctx.now)
        if not r.known:
            return Result(UNKNOWN, r.simulated)
        return Result(r.value in self.values, r.simulated)

    def signals(self) -> set[str]:
        return {self.signal}


class _Threshold(Condition):

    def __init__(self, signal: str, level: float, clear_at: float | None, rising: bool):
        if clear_at is not None:
            if rising and clear_at > level:
                raise ValueError(f"{signal}: above {level} needs clear_at <= {level}")
            if not rising and clear_at < level:
                raise ValueError(f"{signal}: below {level} needs clear_at >= {level}")
        self.signal, self.level, self.rising = signal, level, rising
        self.clear_at = level if clear_at is None else clear_at
        self.active = False

    def evaluate(self, ctx: Ctx) -> Result:
        r = ctx.table.read(self.signal, ctx.now)
        if not r.known:
            return Result(UNKNOWN, r.simulated)
        v = float(r.value)
        if self.rising:
            self.active = v >= self.clear_at if self.active else v > self.level
        else:
            self.active = v <= self.clear_at if self.active else v < self.level
        return Result(self.active, r.simulated)

    def signals(self) -> set[str]:
        return {self.signal}


def Above(signal: str, level: float, clear_at: float | None = None) -> _Threshold:
    return _Threshold(signal, level, clear_at, rising=True)


def Below(signal: str, level: float, clear_at: float | None = None) -> _Threshold:
    return _Threshold(signal, level, clear_at, rising=False)


class _Extreme:

    __slots__ = ("highest", "queue")

    def __init__(self, highest: bool):
        self.highest = highest
        self.queue: deque[tuple[float, float]] = deque()

    def add(self, t: float, v: float) -> None:
        q = self.queue
        if self.highest:
            while q and q[-1][1] <= v:
                q.pop()
        else:
            while q and q[-1][1] >= v:
                q.pop()
        q.append((t, v))

    def drop_before(self, t: float) -> None:
        q = self.queue
        while q and q[0][0] < t:
            q.popleft()


class Rise(Condition):

    def __init__(self, signal: str, by: float, within: float, falling: bool = False, floor: float | None = None):
        self.signal, self.by, self.within, self.falling, self.floor = signal, by, within, falling, floor
        self.samples: deque[tuple[float, float]] = deque()
        self._recent = _Extreme(highest=falling)
        self._first = _Extreme(highest=not falling)
        self._later: deque[tuple[float, float]] = deque()
        self._nan_at: float | None = None

    def _bands(self, now: float, v: float | None = None) -> tuple[list[float], list[float]]:
        t0 = self.samples[0][0]
        first = [x for t, x in self.samples if t - t0 < self.floor]
        last = [x for t, x in self.samples if now - t <= self.floor] + ([] if v is None else [v])
        return first, last

    def evaluate(self, ctx: Ctx) -> Result:
        r = ctx.table.read(self.signal, ctx.now)
        if not r.known:
            return Result(UNKNOWN, r.simulated)
        return self._step(ctx.now, float(r.value), r.simulated)

    def preload(self, points: list[tuple[float, float]]) -> int:
        for t, v in points:
            self._step(t, float(v), False)
        return len(self.samples)

    def _step(self, now: float, v: float, simulated: bool) -> Result:
        if not self.samples or now - self.samples[-1][0] >= self.within / 600:
            self.samples.append((now, v))
            self._recent.add(now, v)
            if self.floor:
                self._later.append((now, v))
            if v != v:
                self._nan_at = now
        while self.samples and now - self.samples[0][0] > self.within:
            self.samples.popleft()
        t0 = self.samples[0][0]
        self._recent.drop_before(t0)
        if self.floor:
            self._first.drop_before(t0)
            later = self._later
            while later and later[0][0] - t0 < self.floor:
                t, x = later.popleft()
                self._first.add(t, x)
            self._first.drop_before(t0)
            recent = self._recent.queue
            while recent and now - recent[0][0] > self.floor:
                recent.popleft()
        if self._nan_at is not None and self._nan_at >= t0:
            return Result(self._scan(now, v) >= self.by, simulated)
        if self.floor:
            end = self._recent.queue[0][1] if self._recent.queue else v
            if (v > end) if self.falling else (v < end):
                end = v
            start = self._first.queue[0][1]
        else:
            end, start = v, self._recent.queue[0][1]
        return Result((start - end if self.falling else end - start) >= self.by, simulated)

    def _scan(self, now: float, v: float) -> float:
        if self.floor:
            first, last = self._bands(now, v)
            return (min(first) - max(last)) if self.falling else (min(last) - max(first))
        if self.falling:
            return max(s[1] for s in self.samples) - v
        return v - min(s[1] for s in self.samples)

    def rate(self, min_span: float = 20.0) -> float | None:
        if len(self.samples) < 2:
            return None
        if self.floor:
            t0, t1 = self.samples[0][0], self.samples[-1][0]
            first, last = self._bands(t1)
            if t1 - t0 < max(min_span, self.floor) or not first or not last:
                return None
            med = lambda xs: sorted(xs)[len(xs) // 2]
            moved = (med(first) - med(last)) if self.falling else (med(last) - med(first))
            span = (t1 - self.floor / 2) - (t0 + self.floor / 2)
            return moved / span if moved > 0 and span > 0 else None
        edge = max if self.falling else min
        ext = edge(s[1] for s in self.samples)
        t_ext = max(t for t, x in self.samples if x == ext)
        changes = [(t, v) for (t0, v0), (t, v) in zip(self.samples, list(self.samples)[1:]) if v != v0 and t > t_ext]
        if len(changes) < 2 or changes[-1][0] - changes[0][0] < min_span:
            return None
        (t1, v1), (t2, v2) = changes[0], changes[-1]
        moved = (v1 - v2) if self.falling else (v2 - v1)
        return moved / (t2 - t1) if moved > 0 else None

    def signals(self) -> set[str]:
        return {self.signal}


class Starts(Condition):

    def __init__(self, signal: str, at_least: int, within: float):
        if at_least < 1:
            raise ValueError(f"{signal}: starts at_least must be >= 1")
        self.signal, self.at_least, self.within = signal, at_least, within
        self.last: bool | None = None
        self.edges: deque[float] = deque()

    def evaluate(self, ctx: Ctx) -> Result:
        r = ctx.table.read(self.signal, ctx.now)
        while self.edges and ctx.now - self.edges[0] > self.within:
            self.edges.popleft()
        if not r.known:
            self.last = None
            return Result(UNKNOWN, r.simulated)
        on = bool(r.value)
        if on and self.last is False:
            self.edges.append(ctx.now)
        self.last = on
        return Result(len(self.edges) >= self.at_least, r.simulated)

    def signals(self) -> set[str]:
        return {self.signal}


class Stale(Condition):

    def __init__(self, signal: str, seconds: float):
        self.signal, self.seconds = signal, seconds
        self.since: float | None = None

    def evaluate(self, ctx: Ctx) -> Result:
        if self.since is None:
            self.since = ctx.now
        r = ctx.table.read(self.signal, ctx.now)
        if r.simulated:
            return Result(not r.known, True)
        if r.age is None:
            return Result(ctx.now - self.since > self.seconds)
        if not r.known and r.age <= ctx.table.max_age(self.signal):
            return Result(True)
        return Result(r.age > self.seconds)

    def signals(self) -> set[str]:
        return {self.signal}


class Diff(Condition):

    def __init__(self, signal_a: str, signal_b: str, level: float, clear_at: float | None = None,
                 a_less: str | None = None, wrap: float | None = None):
        if clear_at is not None and clear_at > level:
            raise ValueError(f"diff: clear_at {clear_at} must be <= above {level}")
        if wrap is not None and not 0 < level < wrap / 2:
            raise ValueError(f"diff: with wrap {wrap}, above must be between 0 and {wrap / 2}")
        self.signal_a, self.signal_b, self.level = signal_a, signal_b, level
        self.a_less, self.wrap = a_less, wrap
        self.clear_at = level if clear_at is None else clear_at
        self.active = False

    def evaluate(self, ctx: Ctx) -> Result:
        reads = [ctx.table.read(s, ctx.now) for s in (self.signal_a, self.signal_b, self.a_less) if s]
        sim = any(r.simulated for r in reads)
        if not all(r.known for r in reads):
            return Result(UNKNOWN, sim)
        d = float(reads[0].value) - float(reads[1].value)
        if self.a_less:
            d -= float(reads[2].value)
        if self.wrap:
            d = (d + self.wrap / 2) % self.wrap - self.wrap / 2
        d = abs(d)
        self.active = d >= self.clear_at if self.active else d > self.level
        return Result(self.active, sim)

    def signals(self) -> set[str]:
        return {s for s in (self.signal_a, self.signal_b, self.a_less) if s}


class RuleActive(Condition):

    def __init__(self, rule_id: str):
        self.rule_id = rule_id

    def evaluate(self, ctx: Ctx) -> Result:
        return Result(self.rule_id in ctx.active, self.rule_id in ctx.sim_active)

    def signals(self) -> set[str]:
        return set()


class All(Condition):
    def __init__(self, parts: list[Condition]):
        if not parts:
            raise ValueError("all: needs at least one condition")
        self.parts = parts

    def evaluate(self, ctx: Ctx) -> Result:
        results = [p.evaluate(ctx) for p in self.parts]
        sim = any(x.simulated for x in results)
        if any(x.value is False for x in results):
            return Result(False, sim)
        if any(x.value is UNKNOWN for x in results):
            return Result(UNKNOWN, sim)
        return Result(True, sim)

    def signals(self) -> set[str]:
        return set().union(*(p.signals() for p in self.parts))


class Any_(Condition):
    def __init__(self, parts: list[Condition]):
        if not parts:
            raise ValueError("any: needs at least one condition")
        self.parts = parts

    def evaluate(self, ctx: Ctx) -> Result:
        results = [p.evaluate(ctx) for p in self.parts]
        sim = any(x.simulated for x in results)
        if any(x.value is True for x in results):
            return Result(True, sim)
        if any(x.value is UNKNOWN for x in results):
            return Result(UNKNOWN, sim)
        return Result(False, sim)

    def signals(self) -> set[str]:
        return set().union(*(p.signals() for p in self.parts))


class Not(Condition):
    def __init__(self, part: Condition):
        self.part = part

    def evaluate(self, ctx: Ctx) -> Result:
        r = self.part.evaluate(ctx)
        if r.value is UNKNOWN:
            return r
        return Result(not r.value, r.simulated)

    def signals(self) -> set[str]:
        return self.part.signals()


class For(Condition):

    def __init__(self, part: Condition, seconds: float):
        self.part, self.seconds = part, seconds
        self.since: float | None = None
        self.met = False

    @property
    def pending(self) -> bool:
        return self.since is not None and not self.met

    def evaluate(self, ctx: Ctx) -> Result:
        r = self.part.evaluate(ctx)
        if r.value is not True:
            self.since, self.met = None, False
            return r
        if self.since is None:
            self.since = ctx.now
        self.met = ctx.now - self.since >= self.seconds
        return Result(self.met, r.simulated)

    def signals(self) -> set[str]:
        return self.part.signals()


class Latch(Condition):

    def __init__(self, set_: Condition, reset: Condition, quiet: float = 0.0):
        self.set_, self.reset, self.quiet = set_, reset, quiet
        self.quiet_since: float | None = None
        self.parts = [set_, reset]
        self.latched = False
        self.latched_sim = False

    def evaluate(self, ctx: Ctx) -> Result:
        s = self.set_.evaluate(ctx)
        r = self.reset.evaluate(ctx)
        if s.met:
            self.latched, self.latched_sim = True, s.simulated
            self.quiet_since = None
        elif self.latched:
            if not r.met:
                self.quiet_since = None
            else:
                if self.quiet_since is None:
                    self.quiet_since = ctx.now
                if ctx.now - self.quiet_since >= self.quiet:
                    self.latched, self.latched_sim, self.quiet_since = False, False, None
        if self.latched:
            return Result(True, self.latched_sim)
        return Result(UNKNOWN if s.value is UNKNOWN else False, s.simulated)

    def signals(self) -> set[str]:
        return self.set_.signals() | self.reset.signals()


_DUR = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)?\s*$")
_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, None: 1}


def duration(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    m = _DUR.match(str(value))
    if not m:
        raise ValueError(f"bad duration: {value!r} (use e.g. 15s, 5m, 1h)")
    return float(m.group(1)) * _UNITS[m.group(2)]


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what}: expected a number, got {value!r} (units live in signals.yml)")
    return float(value)


_LEAF_KEYS = {"is", "in", "above", "below", "clear_at", "rise", "fall", "starts", "stale", "for"}


def build(spec: Any, known_signals: set[str] | None = None) -> Condition:
    if not isinstance(spec, dict) or len(spec) != 1:
        raise ValueError(f"a condition is a one-key mapping, got {spec!r}")
    (key, body), = spec.items()
    if key == "all":
        return All([build(s, known_signals) for s in _as_list(body, "all")])
    if key == "any":
        return Any_([build(s, known_signals) for s in _as_list(body, "any")])
    if key == "not":
        return Not(build(body, known_signals))
    if key == "latch":
        if not isinstance(body, dict) or not {"set", "reset"} <= set(body) or not set(body) <= {"set", "reset", "quiet"}:
            raise ValueError("latch: expects {set: <condition>, reset: <condition>[, quiet: <duration>]}")
        return Latch(build(body["set"], known_signals), build(body["reset"], known_signals),
                     duration(body["quiet"]) if "quiet" in body else 0.0)
    if key == "held":
        if not isinstance(body, dict) or set(body) != {"of", "for"}:
            raise ValueError("held: expects {of: <condition>, for: <duration>}")
        return For(build(body["of"], known_signals), duration(body["for"]))
    if key == "active":
        if not isinstance(body, str):
            raise ValueError("active: expects a rule id, e.g. {active: WF-101}")
        return RuleActive(body)
    if key == "diff":
        if not isinstance(body, dict):
            raise ValueError("diff: expects {a: <signal>, b: <signal>, above: <number>[, clear_at: <number>]"
                             "[, a_less: <signal>][, wrap: <number>][, for: <duration>]}")
        required = {"a", "b", "above"}
        allowed = required | {"clear_at", "for", "a_less", "wrap"}
        if not required <= set(body) or not set(body) <= allowed:
            raise ValueError(f"diff: expects keys {sorted(required)}, optional {sorted(allowed - required)}, got {sorted(body)}")
        named = [body[k] for k in ("a", "b", "a_less") if k in body]
        if not all(isinstance(s, str) for s in named):
            raise ValueError("diff: a, b and a_less must be signal names")
        if known_signals is not None:
            for s in named:
                if s not in known_signals:
                    raise ValueError(f"diff: unknown signal {s} (not in signals.yml)")
        cond: Condition = Diff(body["a"], body["b"], _number(body["above"], "diff"),
                               None if "clear_at" not in body else _number(body["clear_at"], "diff"),
                               a_less=body.get("a_less"),
                               wrap=None if "wrap" not in body else _number(body["wrap"], "diff"))
        if "for" in body:
            cond = For(cond, duration(body["for"]))
        return cond
    return _leaf(key, body, known_signals)


def _as_list(body: Any, what: str) -> list:
    if not isinstance(body, list):
        raise ValueError(f"{what}: expects a list")
    return body


def _leaf(signal: str, opts: Any, known: set[str] | None) -> Condition:
    if known is not None and signal not in known:
        raise ValueError(f"unknown signal: {signal} (not in signals.yml)")
    if not isinstance(opts, dict) or not opts:
        raise ValueError(f"{signal}: needs options, e.g. {{is: true}}")
    extra = set(opts) - _LEAF_KEYS
    if extra:
        raise ValueError(f"{signal}: unknown option(s) {sorted(extra)}")
    base_keys = [k for k in ("is", "in", "above", "below", "rise", "fall", "starts", "stale") if k in opts]
    if len(base_keys) != 1:
        raise ValueError(f"{signal}: exactly one of is / in / above / below / rise / fall / starts / stale, got {base_keys}")
    k = base_keys[0]
    if "clear_at" in opts and k not in ("above", "below"):
        raise ValueError(f"{signal}: clear_at only goes with above / below")
    if k == "is":
        cond: Condition = Is(signal, opts["is"])
    elif k == "in":
        if not isinstance(opts["in"], list) or not opts["in"]:
            raise ValueError(f"{signal}: in expects a non-empty list")
        cond = In(signal, opts["in"])
    elif k == "above":
        cond = Above(signal, _number(opts["above"], signal),
                     None if "clear_at" not in opts else _number(opts["clear_at"], signal))
    elif k == "below":
        cond = Below(signal, _number(opts["below"], signal),
                     None if "clear_at" not in opts else _number(opts["clear_at"], signal))
    elif k in ("rise", "fall"):
        r = opts[k]
        if not isinstance(r, dict) or not {"by", "within"} <= set(r) or not set(r) <= {"by", "within", "floor"}:
            raise ValueError(f"{signal}: {k} needs {{by: <number>, within: <duration>[, floor: <duration>]}}")
        cond = Rise(signal, _number(r["by"], signal), duration(r["within"]), falling=(k == "fall"),
                    floor=duration(r["floor"]) if r.get("floor") is not None else None)
    elif k == "starts":
        s = opts["starts"]
        if not isinstance(s, dict) or set(s) != {"at_least", "within"}:
            raise ValueError(f"{signal}: starts needs {{at_least: <count>, within: <duration>}}")
        n = s["at_least"]
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError(f"{signal}: starts at_least must be a whole number >= 1")
        if "for" in opts:
            raise ValueError(f"{signal}: starts already has a window; drop 'for'")
        cond = Starts(signal, n, duration(s["within"]))
    else:
        cond = Stale(signal, duration(opts["stale"]))
    if "for" in opts:
        if k == "stale":
            raise ValueError(f"{signal}: stale already has a duration; drop 'for'")
        cond = For(cond, duration(opts["for"]))
    return cond
