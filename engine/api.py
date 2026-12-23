"""
Purpose: HTTP API: status, alarms, signals, rules, acknowledge, mode, simulate, test pages.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import time
import urllib.request
import unicodedata
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .builtins.fill import WatermakerFilling
from .builtins.hot_water import Refused as HotWaterRefused
from .builtins.watchkeeper import Refused as WatchRefused
from .builtins.restock import AlarmUp
from .builtins.expected import Refused
from .builtins.mode import MODES, SECURED
from .arbiter import _io_inputs
from .core import _cond_signals
from .signals import UNKNOWN
from .trigger import plan_for


log = logging.getLogger("engine.api")


def _finite(v: Any, path: str, found: list[str]) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        found.append(path)
        return None
    if isinstance(v, dict):
        return {k: _finite(x, f"{path}.{k}" if path else str(k), found) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_finite(x, f"{path}.{i}" if path else str(i), found) for i, x in enumerate(v)]
    return v


class FiniteJSONResponse(JSONResponse):
    _reported: set[str] = set()

    def render(self, content: Any) -> bytes:
        try:
            return super().render(content)
        except ValueError:
            found: list[str] = []
            body = super().render(_finite(content, "", found))
            new = sorted(set(found) - self._reported)
            if new:
                self._reported.update(new)
                log.warning("api: non-finite number sent as null at %s", ", ".join(new))
            return body


class AckBody(BaseModel):
    by: str = Field("", max_length=40)


class ResetBody(BaseModel):
    by: str = Field("", max_length=40)
    force: bool = False


class ModeBody(BaseModel):
    mode: str
    by: str = Field("", max_length=40)


class TriggerBody(BaseModel):
    seconds: float = Field(60.0, gt=0, le=3600)
    by: str = Field("", max_length=40)


class SimulateBody(BaseModel):
    signal: str
    value: Any
    seconds: float = Field(60.0, gt=0, le=3600)
    by: str = Field("", max_length=40)


class TestBenchBody(BaseModel):
    value: Any
    by: str = Field("", max_length=40)


class RoutePlanWaypoint(BaseModel):
    name: str = Field("", max_length=80)
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)

class RoutePlanLeg(BaseModel):
    from_wp: str = Field("", max_length=80)
    to_wp: str = Field("", max_length=80)
    distance_nm: float = Field(..., ge=0)
    mode: str = Field("motor", max_length=20)

class RoutePlanBody(BaseModel):
    route_name: str = Field(..., max_length=100)
    destination: str = Field(..., max_length=20)
    departure: str = Field(..., max_length=40)
    eta: str = Field(..., max_length=40)
    waypoints: list[RoutePlanWaypoint] = Field(default_factory=list)
    legs: list[RoutePlanLeg] = Field(default_factory=list)
    total_nm: float | None = None
    total_fuel_gal: float | None = None
    source: str = Field("route-planner", max_length=40)
    by: str = Field("", max_length=40)
    pob: int | None = Field(None, ge=1, le=99)

class VsdBody(BaseModel):
    destination: str | None = Field(None, max_length=20)
    eta_utc: str | None = Field(None, max_length=30)
    pob: int | None = Field(None, ge=1, le=99)
    nav_status: int | None = Field(None, ge=0, le=15)
    from_plan: bool = False
    by: str = Field("", max_length=40)


class VolumeBody(BaseModel):
    delta: int | None = Field(None, ge=-24, le=24)
    level: int | None = Field(None, ge=0, le=24)
    zone: int | None = Field(None, ge=1, le=2)
    by: str = Field("", max_length=40)


def _jsonable(v: Any) -> Any:
    if v is UNKNOWN:
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v if isinstance(v, (bool, int, float, str, type(None))) else str(v)


def _readiness(engine, r, now: float) -> dict:
    pol, pending = engine.arbiter.policy, {s.name for s in engine.cfg.pending_signals()}
    drives = set(r.sets) | set(r.after_unacked[1] if r.after_unacked else {})
    blockers = [f"drives io.{f} ({pol.circuit(f)})" for f in sorted(drives) if pol.circuit(f) != "live"]
    blockers += [f"reads io.{f} ({pol.circuit(f)})" for f in sorted(_io_inputs(r))
                 if f in pol.state and pol.circuit(f) != "live"]
    reads = sorted(_cond_signals(r.cond) | _cond_signals(r.when))
    blockers += [f"{s} has no source yet" for s in reads if s in pending]
    stale = [s for s in reads if s not in pending and not s.startswith(("mode", "host.")) and
             not engine.table.read(s, now).known]
    if drives and engine.role != "active":
        blockers.append(f"relays need the bus (engine {engine.role})")
    notes = [f"no fresh data: {', '.join(stale)}"] if stale else []
    return {"kind": "drives relays" if drives else "alert only", "blockers": blockers,
            "ready": not blockers and not stale, "readiness_notes": notes}


class FillBody(BaseModel):
    tank: str = Field(..., max_length=20)
    on: bool = True
    by: str = Field("", max_length=40)


class ExpectedBody(BaseModel):
    action: str = Field(..., max_length=20)
    target: str = Field(..., max_length=80)
    by: str = Field("", max_length=40)
    channel: str = Field("", max_length=20)
    why: str = Field("", max_length=120)
    confirm: str = Field("", max_length=80)
    low: float | None = None
    high: float | None = None


class RestockBody(BaseModel):
    box: str = Field(..., max_length=20)
    answer: str = Field("restock", max_length=10)
    by: str = Field("", max_length=40)
    source: str = Field("", max_length=80)


class HotWaterBody(BaseModel):
    on: bool = True
    by: str = Field("", max_length=40)


class WatchBody(BaseModel):
    action: str = Field(..., pattern="^(start|end|up)$")
    by: str = Field("", max_length=40)


class WatchRosterBody(BaseModel):
    crew: str | None = None
    by: str = Field("", max_length=40)


class RelayTestBody(BaseModel):
    function: str = Field(..., max_length=60)
    on: bool
    by: str = Field("", max_length=40)
    probe: bool = False


class SwitchBody(BaseModel):
    on: bool
    by: str = Field("", max_length=40)


class NightWatchBody(BaseModel):
    armed: bool
    by: str = Field("", max_length=40)


class SuspendBody(BaseModel):
    password: str = Field(..., min_length=1, max_length=20)
    by: str = Field("", max_length=40)


class ReloadBody(BaseModel):
    by: str = Field("", max_length=40)


class AisSilentBody(BaseModel):
    silent: bool
    by: str = Field("", max_length=40)


BOX_MODES = ("DOCK", "MOTOR")
BOX_BY = "anchor-box"


def crew_aboard(engine, now: float) -> list[str]:
    out = []
    for s in engine.cfg.signals.values():
        if s.source == "lan":
            r = engine.table.read(s.name, now)
            if r.known and r.value is True:
                out.append(s.name)
    return sorted(out)


def secured_mode(engine) -> str | None:
    return engine.mode.manual if engine.mode.manual in SECURED else None


def box_mode_view(engine, now: float) -> dict:
    sec = secured_mode(engine)
    crew = crew_aboard(engine, now)
    return {"mode": sec or engine.mode.current, "secured": sec is not None, "crew_aboard": crew,
            "leave_ok": sec is None or bool(crew), "box_modes": list(BOX_MODES)}


ALERT_SEVERITIES = ("EMERGENCY", "ALARM")
ALERT_TEXT_MAX = 340
_FOLD = {"‐": "-", "‑": "-", "–": "-", "—": "-", "−": "-", " ": " ",
         "‘": "'", "’": "'", "“": '"', "”": '"', "…": "...", "°": " deg",
         "→": "->", "←": "<-", "×": "x", "≤": "<=", "≥": ">=", "±": "+/-"}


def _box_text(msg: str | None, rule: str) -> str:
    t = "".join(_FOLD.get(ch, ch) for ch in (msg or rule))
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > ALERT_TEXT_MAX:
        cut = t[:ALERT_TEXT_MAX - 3]
        if " " in cut[ALERT_TEXT_MAX // 2:]:
            cut = cut[:cut.rfind(" ")]
        t = cut.rstrip(" ,;:-") + "..."
    return t


def alerts_view(ann, now: float, max_n: int, rules=None) -> dict:
    alarms = [a for a in ann.active.values() if a.severity in ALERT_SEVERITIES]
    alarms.sort(key=lambda a: (ALERT_SEVERITIES.index(a.severity), a.rule in ann.acked, -a.since, a.rule))
    unacked = sum(1 for a in alarms if a.rule not in ann.acked)
    return {"seq": ann.seq, "total": len(alarms), "unacked": unacked,
            "sounding": any(not a.simulated for a in ann.sounding()),
            "alerts": [{"id": a.rule, "sev": a.severity, "acked": a.rule in ann.acked, "sim": a.simulated,
                        "age_s": max(0, int(now - a.since)), **({"rst": True} if _box_may_reset(rules, a.rule) else {}),
                        "text": _box_text(a.message, a.rule)}
                       for a in alarms[:max_n]]}


def _box_may_reset(rules, rid: str) -> bool:
    r = rules.rules.get(rid) if rules is not None else None
    return bool(r is not None and r.clear == "manual" and rules.reset_refusal(rid) is None)


def make_app(engine, token: str | None, clock: Callable[[], float] = time.monotonic,
             night_token: str | None = None, box_reset: bool = False, cameras=None) -> FastAPI:
    app = FastAPI(title="boat-automation rules engine", version="1", docs_url="/docs", redoc_url=None,
                  default_response_class=FiniteJSONResponse)

    def writer(authorization: str | None = Header(None)) -> None:
        if not token:
            raise HTTPException(503, "writes disabled - no API token configured on this engine")
        given = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(401, "bad or missing bearer token")

    def night_writer(authorization: str | None = Header(None)) -> None:
        tokens = [t for t in (token, night_token) if t]
        if not tokens:
            raise HTTPException(503, "writes disabled - no API token configured on this engine")
        given = (authorization or "").removeprefix("Bearer ").strip().encode()
        if not any(hmac.compare_digest(given, t.encode()) for t in tokens):
            raise HTTPException(401, "bad or missing bearer token")

    def mode_writer(authorization: str | None = Header(None)) -> str:
        tokens = [(t, k) for t, k in ((token, "full"), (night_token, "box")) if t]
        if not tokens:
            raise HTTPException(503, "writes disabled - no API token configured on this engine")
        given = (authorization or "").removeprefix("Bearer ").strip().encode()
        for t, kind in tokens:
            if hmac.compare_digest(given, t.encode()):
                return kind
        raise HTTPException(401, "bad or missing bearer token")

    def reset_writer(authorization: str | None = Header(None)) -> str:
        tokens = [(t, k) for t, k in ((token, "full"), (night_token if box_reset else None, "box")) if t]
        if not tokens:
            raise HTTPException(503, "writes disabled - no API token configured on this engine")
        given = (authorization or "").removeprefix("Bearer ").strip().encode()
        for t, kind in tokens:
            if hmac.compare_digest(given, t.encode()):
                return kind
        raise HTTPException(401, "bad or missing bearer token")

    def who(by: str) -> str:
        return f"api:{by or '?'}"

    @app.get("/status")
    async def status():
        return engine.status(clock())

    @app.get("/alarms")
    async def alarms():
        return engine.status(clock())["alarms"]

    @app.get("/alerts")
    async def alerts(max: int = Query(4, ge=1, le=10)):
        return alerts_view(engine.ann, clock(), max, engine.rules if box_reset else None)

    @app.get("/anchor-zone")
    async def anchor_zone():
        return engine.anchor_zone.view()

    @app.get("/signals")
    async def signals():
        now = clock()
        out = {}
        for n in engine.table.names():
            r = engine.table.read(n, now)
            out[n] = {"value": _jsonable(r.value), "known": r.known, "simulated": r.simulated,
                      "age_s": None if r.age is None else round(r.age, 2)}
            if n.startswith("io."):
                out[n]["circuit"] = engine.arbiter.policy.circuit(n[3:])
        return out

    @app.get("/rules")
    async def rules():
        out = []
        now = clock()
        for rid, r in engine.rules.rules.items():
            out.append({**_readiness(engine, r, now),
                        "id": rid, "mode": r.mode, "state": r.state.value, "severity": r.severity,
                        "simulated": r.simulated, "clear": r.clear, "purpose": r.purpose,
                        "reads": sorted(_cond_signals(r.cond) | _cond_signals(r.when)),
                        "sets": {f: v for f, v in r.sets.items()},
                        "after_unacked": ({"seconds": r.after_unacked[0], "sets": dict(r.after_unacked[1])}
                                          if r.after_unacked else None)})
        return out

    @app.get("/rules/{rule}/trigger-plan")
    async def trigger_plan(rule: str):
        if rule not in engine.rules.rules:
            raise HTTPException(404, f"no rule {rule}")
        return plan_for(rule, engine.rules).as_dict()

    @app.get("/notifications")
    async def notifications():
        now = clock()
        items = engine.fwd.snapshot(engine.table, engine.ann, now)
        fwd_count = sum(1 for r in items if r["forwarded"])
        unlisted_alarm = sum(1 for r in items if not r["forwarded"] and r["state"] in ("alert", "warn", "alarm", "emergency"))
        return {"ts": now, "count": len(items), "forwarded": fwd_count,
                "unlisted_alarm_count": unlisted_alarm, "notifications": items}

    @app.post("/ack", dependencies=[Depends(night_writer)])
    async def ack(body: AckBody):
        engine.note_tap(who(body.by))
        return {"acked": engine.ack(clock(), by=who(body.by))}

    @app.post("/reset/{rule}")
    async def reset(rule: str, body: ResetBody, kind: str = Depends(reset_writer)):
        if rule not in engine.rules.rules:
            raise HTTPException(404, f"no rule {rule}")
        by = body.by
        if kind == "box":
            if body.force:
                raise HTTPException(403, "force needs the phone or cockpit tablet")
            if engine.rules.rules[rule].clear != "manual":
                raise HTTPException(403, f"{rule} clears by itself - nothing to reset")
            by = BOX_BY
        why = engine.rules.reset_refusal(rule, allow_unknown=body.force)
        if why:
            raise HTTPException(409, why)
        engine.reset(rule, clock(), by=who(by) + (" FORCED (input not readable)" if body.force
                                                  and engine.rules.rules[rule].last is not False else ""))
        engine.note_tap(who(by))
        return {"reset": rule}

    @app.get("/mode")
    async def get_mode():
        return box_mode_view(engine, clock())

    @app.post("/mode")
    async def mode(body: ModeBody, kind: str = Depends(mode_writer)):
        if body.mode not in MODES:
            raise HTTPException(400, f"mode must be one of {list(MODES)}")
        now = clock()
        by = body.by
        if kind == "box":
            if body.mode not in BOX_MODES:
                raise HTTPException(403, f"the anchor box may set only {list(BOX_MODES)}")
            cur = secured_mode(engine)
            if cur is not None and body.mode != cur and not crew_aboard(engine, now):
                raise HTTPException(403, f"{cur} armed, no crew phone aboard - end it from the phone or "
                                         "cockpit tablet")
            by = BOX_BY
        engine.set_mode(body.mode, now, by=who(by))
        if body.mode == "AWAY":
            engine.note_leaving(who(by))
        else:
            engine.note_tap(who(by))
        return {"mode": body.mode, "manual": True}

    @app.get("/night-watch")
    async def night_watch():
        return engine.night.view()

    @app.post("/night-watch", dependencies=[Depends(night_writer)])
    async def set_night_watch(body: NightWatchBody):
        engine.set_night_watch(body.armed, clock(), by=who(body.by))
        engine.note_tap(who(body.by))
        return engine.night.view()

    @app.get("/watch")
    async def watch():
        return engine.watch.view(clock())

    @app.post("/watch")
    async def set_watch(body: WatchBody, kind: str = Depends(mode_writer)):
        by = body.by
        if kind == "box":
            if body.action != "up":
                raise HTTPException(403, "the anchor box may only tap I'm up - start / end the watch on the cockpit tablet")
            by = BOX_BY
        try:
            engine.set_watch(body.action, clock(), by=who(by))
        except WatchRefused as ex:
            raise HTTPException(409, str(ex))
        engine.note_tap(who(by))
        return engine.watch.view(clock())

    @app.get("/watch/roster")
    async def watch_roster():
        return engine.watch.roster_view()

    @app.post("/watch/roster", dependencies=[Depends(mode_writer)])
    async def set_watch_roster(body: WatchRosterBody):
        try:
            engine.set_watch_roster(body.crew, clock(), by=who(body.by))
        except WatchRefused as ex:
            raise HTTPException(409, str(ex))
        return engine.watch.roster_view()

    @app.get("/fill")
    async def fill():
        return engine.fill.view(engine.table, clock())

    @app.get("/hot-water")
    async def hot_water():
        return engine.hot_water_view(clock())

    @app.post("/hot-water", dependencies=[Depends(night_writer)])
    async def set_hot_water(body: HotWaterBody):
        try:
            engine.set_hot_water(body.on, clock(), by=who(body.by))
        except HotWaterRefused as ex:
            raise HTTPException(409, str(ex))
        engine.note_tap(who(body.by))
        return engine.hot_water_view(clock())

    @app.get("/expected")
    async def expected():
        return engine.expected_view(clock())

    @app.post("/expected")
    async def set_expected(body: ExpectedBody, kind: str = Depends(mode_writer)):
        try:
            res = engine.set_expected(body.action, body.target, clock(), by=who(body.by), channel=body.channel or kind,
                                      why=body.why, confirm=body.confirm, token=kind, low=body.low, high=body.high)
        except KeyError:
            raise HTTPException(400, f"unknown target {body.target!r}")
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Refused as e:
            raise HTTPException(409, str(e))
        if body.action not in ("preview_rule",):
            engine.note_tap(who(body.by))
        return res

    @app.get("/restock")
    async def restock():
        return engine.restock_view()

    @app.post("/restock", dependencies=[Depends(night_writer)])
    async def set_restock(body: RestockBody):
        try:
            engine.set_restock(body.box, body.answer, clock(), by=who(body.by), source=body.source)
        except KeyError:
            raise HTTPException(400, f"box must be one of {sorted(engine.restock.boxes)}")
        except ValueError as e:
            raise HTTPException(400, str(e))
        except AlarmUp as e:
            raise HTTPException(409, str(e))
        engine.note_tap(who(body.by))
        return engine.restock_view()

    @app.post("/fill", dependencies=[Depends(night_writer)])
    async def set_fill(body: FillBody):
        try:
            engine.set_fill(body.tank, body.on, clock(), by=who(body.by))
        except KeyError:
            raise HTTPException(400, f"tank must be one of {sorted(engine.fill.tanks)}")
        except WatermakerFilling as e:
            raise HTTPException(409, str(e))
        engine.note_tap(who(body.by))
        return engine.fill.view(engine.table, clock())

    @app.post("/simulate", dependencies=[Depends(writer)])
    async def simulate(body: SimulateBody):
        if body.signal not in engine.table.names():
            raise HTTPException(400, f"undeclared signal {body.signal}")
        engine.simulate(body.signal, body.value, clock(), body.seconds, by=who(body.by))
        return {"simulating": body.signal, "value": body.value, "seconds": body.seconds}

    @app.post("/rules/{rule}/trigger", dependencies=[Depends(writer)])
    async def trigger(rule: str, body: TriggerBody):
        if rule not in engine.rules.rules:
            raise HTTPException(404, f"no rule {rule}")
        p = plan_for(rule, engine.rules)
        if not p.ok:
            raise HTTPException(409, {"message": "this rule cannot be fired with fixed test values", **p.as_dict()})
        seconds = min(3600.0, max(body.seconds, p.hold_s + 30))
        now = clock()
        for sig, v in p.values.items():
            engine.simulate(sig, v, now, seconds, by=who(f"{body.by} trigger {rule}"))
        return {"triggered": rule, "seconds": seconds, **p.as_dict()}

    @app.post("/simulate/end", dependencies=[Depends(writer)])
    async def simulate_end(body: AckBody):
        if not engine.status(clock())["test"]["active"]:
            return {"ended": False}
        engine.end_test(clock(), f"ended by {who(body.by)}")
        return {"ended": True}

    @app.get("/test")
    async def test_bench_list():
        return engine.test_bench_view()

    @app.post("/test/{name}", dependencies=[Depends(writer)])
    async def test_bench_set(name: str, body: TestBenchBody):
        full = f"test.{name}"
        try:
            engine.set_test(full, body.value, clock(), by=who(body.by))
        except KeyError:
            raise HTTPException(400, f"no test signal {full} (try bool_1, real_1, string_1, position)")
        return {"set": full, "value": body.value}

    @app.delete("/test/{name}", dependencies=[Depends(writer)])
    async def test_bench_clear(name: str, body: AckBody | None = None):
        full = f"test.{name}"
        by = who((body.by if body else "") or "")
        try:
            engine.clear_test(full, clock(), by=by)
        except KeyError:
            raise HTTPException(400, f"no test signal {full}")
        return {"cleared": full}

    @app.get("/test/ui", response_class=HTMLResponse)
    async def test_bench_ui():
        return _TEST_BENCH_HTML

    @app.get("/relay-test")
    async def relay_test_view():
        return engine.relay_test_view(clock())

    @app.post("/relay-test")
    async def relay_test(body: RelayTestBody):
        ok, reason = engine.relay_test(body.function, body.on, clock(), by=who(body.by), probe=body.probe)
        if not ok:
            raise HTTPException(409, reason)
        return {"function": body.function, "on": body.on, "queued": True, "probe": body.probe}

    @app.get("/relay-test/ui", response_class=HTMLResponse)
    async def relay_test_ui():
        return _RELAY_TEST_HTML

    @app.post("/switch/{function}", dependencies=[Depends(night_writer)])
    async def switch_toggle(function: str, body: SwitchBody):
        ok, reason = engine.crew_toggle(function, body.on, clock(), by=who(body.by))
        if not ok:
            raise HTTPException(409, reason)
        engine.note_tap(who(body.by))
        return {"function": function, "on": body.on, "queued": True}

    @app.get("/switches")
    async def switches_view():
        sb_cfg = engine.cfg.engine.get("switch_bank", {})
        switches = sb_cfg.get("switches", [])
        out = []
        for sw in switches:
            fn = sw["function"]
            out.append({
                "function": fn,
                "label": sw.get("label", fn),
                "ch": sw.get("ch"),
                "on": engine.image.get(fn, False),
                "circuit": engine.arbiter.policy.circuit(fn),
            })
        return out

    _SUSPEND_PW = os.environ.get("ENGINE_SUSPEND_PASSWORD", "")

    def check_suspend_pw(given: str) -> None:
        if not _SUSPEND_PW:
            raise HTTPException(403, "suspend is locked: ENGINE_SUSPEND_PASSWORD is not set in engine.env")
        if given != _SUSPEND_PW:
            raise HTTPException(403, "wrong password")

    @app.post("/suspend")
    async def suspend(body: SuspendBody):
        check_suspend_pw(body.password)
        ok, msg, view = engine.suspend(clock(), by=who(body.by))
        if not ok:
            raise HTTPException(409, msg)
        return {"ok": True, "message": msg, "suspended": view}

    @app.post("/resume")
    async def resume(body: SuspendBody):
        check_suspend_pw(body.password)
        ok, msg = engine.resume(clock(), by=who(body.by))
        if not ok:
            raise HTTPException(409, msg)
        return {"ok": True, "message": msg}

    @app.get("/suspend")
    async def suspend_view():
        return engine.suspend_view()

    @app.get("/departure/readiness")
    async def departure_readiness():
        now = clock()
        return engine.departure.readiness(
            engine.table, engine.mode.current,
            list(engine.ann.active.values()), engine.bilge_tracker.view(), now)

    @app.post("/departure/vsd", dependencies=[Depends(mode_writer)])
    async def departure_vsd(body: VsdBody):
        try:
            return engine.send_departure_vsd_for(
                body.destination, body.eta_utc, body.pob, nav_status=body.nav_status,
                from_plan=body.from_plan, by=who(body.by), now=clock())
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/route-plan", dependencies=[Depends(mode_writer)])
    async def receive_route_plan(body: RoutePlanBody):
        return engine.receive_route_plan(body.model_dump(), by=who(body.by), now=clock())

    @app.get("/route-plan")
    async def view_route_plan():
        return engine.route_plan.view()

    @app.post("/ais/silent", dependencies=[Depends(mode_writer)])
    async def ais_silent_toggle(body: AisSilentBody):
        result = engine.toggle_ais_silent(body.silent, by=who(body.by), now=clock())
        result["confirm"] = engine.ais_silent.confirm(engine.table, clock())
        return result

    @app.get("/ais/silent")
    async def ais_silent_status():
        now = clock()
        return {**engine.ais_silent.view(),
                "confirm": engine.ais_silent.confirm(engine.table, now)}

    @app.get("/bmscan-reset")
    async def bmscan_reset_status():
        return engine.bmscan_reset.view()

    @app.get("/io-master")
    async def io_master_view():
        return engine.cfg.io_master

    _reload_log = logging.getLogger("engine.reload")

    @app.post("/reload", dependencies=[Depends(writer)])
    async def reload_config(body: ReloadBody):
        import yaml
        data_dir = Path(engine.cfg.paths.get("data", ""))
        if not data_dir.is_dir():
            raise HTTPException(500, f"data directory not found: {data_dir}")
        rules_path = data_dir / "rules.yml"
        if not rules_path.exists():
            raise HTTPException(500, f"rules.yml not found in {data_dir}")
        try:
            with open(rules_path) as f:
                rules = yaml.safe_load(f)
        except Exception as e:
            raise HTTPException(422, f"rules.yml parse error: {e}")
        if not isinstance(rules, list):
            raise HTTPException(422, "rules.yml must be a list of rule rows")
        from .settings import SettingsStore
        ss = SettingsStore(data_dir.parent / "var" / "settings.sqlite")
        rules = ss.resolve_yaml(rules)
        ss.close()
        ok, msg = engine.reload_rules(rules, clock())
        _reload_log.info("reload by %s: %s", body.by or "?", msg)
        if not ok:
            raise HTTPException(409, msg)
        return {"ok": True, "message": msg, "rules_count": len(engine.rules.rules)}

    if cameras is not None:
        _wh_log = logging.getLogger("engine.reolink.webhook")

        @app.post("/webhook/camera")
        async def webhook_camera(request: Request, channel: int | None = Query(None)):
            body = None
            try:
                raw = await request.body()
                if raw:
                    body = json.loads(raw)
            except Exception:
                pass
            ch = channel
            if ch is None and isinstance(body, dict):
                ch = body.get("channel")
                if ch is None:
                    p = body.get("param") or body.get("data") or {}
                    ch = p.get("channel") if isinstance(p, dict) else None
            if ch is None:
                _wh_log.warning("webhook: no channel in query or body: %s", (raw[:500] if raw else b"(empty)"))
                return {"ok": False, "error": "no channel"}
            try:
                ch = int(ch)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"bad channel {ch!r}"}
            name = cameras.on_webhook(ch)
            if name is None:
                return {"ok": False, "error": f"unknown channel {ch}"}
            _wh_log.debug("webhook: ch%d -> %s", ch, name)
            return {"ok": True, "signal": name, "channel": ch}

    _VOLUME_MIN, _VOLUME_MAX = 0, 24
    _ZONE_PATHS = [
        "entertainment/device/fusion1/output/zone1/volume/master",
        "entertainment/device/fusion1/output/zone2/volume/master",
    ]
    _vol_log = logging.getLogger("engine.entertainment")

    sk_cfg = engine.cfg.engine.get("signalk", {})
    _sk_url = sk_cfg.get("url", "http://127.0.0.1:3000").rstrip("/")
    _sk_token_name = sk_cfg.get("token_env", "SIGNALK_TOKEN")
    _sk_token = os.environ.get(_sk_token_name) if _sk_token_name else None

    def _sk_get(path: str):
        url = f"{_sk_url}/signalk/v1/api/vessels/self/{path}"
        headers = {}
        if _sk_token:
            headers["Authorization"] = f"Bearer {_sk_token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())

    def _sk_put(path: str, value) -> None:
        url = f"{_sk_url}/signalk/v1/api/vessels/self/{path}"
        data = json.dumps({"value": value}).encode()
        headers = {"Content-Type": "application/json"}
        if _sk_token:
            headers["Authorization"] = f"Bearer {_sk_token}"
        req = urllib.request.Request(url, data=data, method="PUT", headers=headers)
        urllib.request.urlopen(req, timeout=5)

    @app.get("/entertainment/volume")
    def entertainment_volume_get(zone: int | None = None):
        try:
            if zone == 1:
                z = _sk_get(_ZONE_PATHS[0])
                return {"zone": 1, "volume": z.get("value")}
            elif zone == 2:
                z = _sk_get(_ZONE_PATHS[1])
                return {"zone": 2, "volume": z.get("value")}
            else:
                z1 = _sk_get(_ZONE_PATHS[0])
                z2 = _sk_get(_ZONE_PATHS[1])
                return {"zone1": z1.get("value"), "zone2": z2.get("value")}
        except Exception as e:
            raise HTTPException(502, f"SignalK unreachable: {e}")

    _ZONE_NAMES = {1: "inside", 2: "outside"}

    @app.post("/entertainment/volume")
    def entertainment_volume_set(body: VolumeBody):
        if body.level is None and body.delta is None:
            raise HTTPException(422, "Provide 'level' (0-24) or 'delta' (-24..+24)")
        targets = ([body.zone - 1] if body.zone else [0, 1])
        ref_idx = targets[0]
        try:
            ref = _sk_get(_ZONE_PATHS[ref_idx])
            cur_vol = ref.get("value", 10)
        except Exception as e:
            raise HTTPException(502, f"SignalK unreachable: {e}")
        if body.level is not None:
            new_vol = max(_VOLUME_MIN, min(_VOLUME_MAX, body.level))
        else:
            new_vol = max(_VOLUME_MIN, min(_VOLUME_MAX, int(cur_vol) + body.delta))
        try:
            for idx in targets:
                _sk_put(_ZONE_PATHS[idx], new_vol)
        except Exception as e:
            raise HTTPException(502, f"SignalK PUT failed: {e}")
        zone_label = _ZONE_NAMES.get(body.zone, "both")
        _vol_log.info("volume zone=%s %d -> %d (%s) by %s",
                      zone_label, cur_vol, new_vol,
                      f"level={body.level}" if body.level is not None else f"delta={body.delta:+d}",
                      who(body.by))
        return {"previous": int(cur_vol), "volume": new_vol,
                "zone": body.zone, "zone_name": zone_label,
                "level": body.level, "delta": body.delta}

    _rt_cfg = engine.cfg.engine.get("routing", {})
    _rt_url = _rt_cfg.get("url", "http://127.0.0.1:8000/routing").rstrip("/")
    _wx_log = logging.getLogger("engine.weather")
    _wx_cache: dict = {}
    _wx_cache_time: float = 0.0
    _WX_CACHE_TTL = 3600
    _wx_fail_time: float = 0.0
    _WX_FAIL_TTL = 300

    def _nearest_idx(arr: list[float], target: float) -> int:
        best_i, best_d = 0, abs(arr[0] - target)
        for i, v in enumerate(arr):
            d = abs(v - target)
            if d < best_d:
                best_i, best_d = i, d
        return best_i

    def _compass(deg: float) -> str:
        dirs = ["north", "northeast", "east", "southeast",
                "south", "southwest", "west", "northwest"]
        return dirs[int((deg + 22.5) % 360 / 45)]

    @app.get("/weather/forecast")
    def weather_forecast_get():
        import time as _time
        nonlocal _wx_cache, _wx_cache_time, _wx_fail_time

        now = _time.time()
        if _wx_cache and (now - _wx_cache_time) < _WX_CACHE_TTL:
            return _wx_cache

        if not _wx_cache and (now - _wx_fail_time) < _WX_FAIL_TTL:
            raise HTTPException(
                502, f"Forecast temporarily unavailable (retry in "
                     f"{int(_WX_FAIL_TTL - (now - _wx_fail_time))}s)")

        url = f"{_rt_url}/api/wx-dashboard"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                dashboard = json.loads(resp.read())
        except Exception as e:
            _wx_fail_time = now
            raise HTTPException(502, f"Routing unreachable: {e}")

        vessel = dashboard.get("vessel_position") or {"lat": 0.0, "lon": 0.0}
        vlat, vlon = vessel["lat"], vessel["lon"]

        days_out = []
        for day in dashboard.get("days", [])[:3]:
            wind = day.get("wind", {})
            lats = wind.get("lats", [])
            lons = wind.get("lons", [])
            if not lats or not lons:
                continue
            li = _nearest_idx(lats, vlat)
            lo = _nearest_idx(lons, vlon)
            speed_row = wind.get("speed_kn", [])
            dir_row = wind.get("from_deg", [])
            speed = speed_row[li][lo] if li < len(speed_row) and lo < len(speed_row[li]) else None
            direction = dir_row[li][lo] if li < len(dir_row) and lo < len(dir_row[li]) else None
            pressure_grid = day.get("pressure", {})
            p_data = pressure_grid.get("hpa", [])
            pressure = p_data[li][lo] if li < len(p_data) and lo < len(p_data[li]) else None
            days_out.append({
                "day": day.get("day"),
                "label": day.get("label", ""),
                "wind_kn": round(speed, 1) if speed is not None else None,
                "wind_from_deg": round(direction) if direction is not None else None,
                "wind_compass": _compass(direction) if direction is not None else None,
                "pressure_hpa": round(pressure, 1) if pressure is not None else None,
            })

        fronts = []
        for f in dashboard.get("fronts", []):
            fronts.append({"type": f.get("type", "unknown")})

        parker = dashboard.get("parker")
        parker_summary = None
        if parker and parker.get("body_text"):
            body = parker["body_text"]
            parker_summary = body[:200] + "..." if len(body) > 200 else body

        result = {
            "source": "routing/open-meteo",
            "generated_utc": dashboard.get("generated_utc"),
            "vessel_lat": vlat,
            "vessel_lon": vlon,
            "days": days_out,
            "front_types": list({f["type"] for f in fronts}) if fronts else [],
            "parker_summary": parker_summary,
        }
        _wx_cache = result
        _wx_cache_time = now
        _wx_log.info("forecast fetched from routing (%d days, %d fronts)",
                     len(days_out), len(fronts))
        return result

    return app


_TEST_BENCH_HTML = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Test Bench</title>
<style>
:root{--bg:#1a1a2e;--card:#16213e;--on:#0f3;--off:#555;--txt:#e0e0e0;--border:#333;
  --bool:#4fc3f7;--real:#ffd54f;--string:#ce93d8;--position:#81c784}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--txt);padding:16px}
h1{font-size:1.3rem;margin-bottom:4px}
.sub{font-size:.8rem;color:#888;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px}
.sig{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:12px}
.sig.active{border-color:var(--on)}
.top{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px}
.name{font-size:.95rem;font-weight:600}
.type{font-size:.7rem;padding:2px 7px;border-radius:10px;font-weight:600}
.type.bool{background:var(--bool);color:#000}
.type.real{background:var(--real);color:#000}
.type.string{background:var(--string);color:#000}
.type.position{background:var(--position);color:#000}
.val{font-size:.85rem;color:#aaa;margin-bottom:8px;min-height:1.2em}
.val.known{color:var(--on);font-weight:600}
.controls{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.controls input,.controls select{background:var(--bg);border:1px solid var(--border);border-radius:4px;
  color:var(--txt);padding:4px 8px;font-size:.85rem}
.controls input[type=number]{width:90px}
.controls input[type=text]{width:120px}
.controls input.coord{width:80px}
.btn{padding:5px 14px;border:none;border-radius:4px;font-size:.8rem;cursor:pointer;font-weight:600}
.btn-set{background:var(--on);color:#000}
.btn-clear{background:#c62828;color:#fff}
.toggle{width:52px;height:28px;border-radius:14px;display:flex;align-items:center;padding:2px;
  cursor:pointer;transition:background .2s}
.toggle.on{background:var(--on)}
.toggle.off{background:var(--off)}
.toggle .dot{width:24px;height:24px;border-radius:50%;background:#fff;transition:transform .2s}
.toggle.on .dot{transform:translateX(24px)}
#status{font-size:.8rem;color:#888;margin-top:10px;text-align:right}
</style>
</head>
<body>
<h1>Test Bench</h1>
<div class="sub">Clip-lead signals for exercising rules. Set a value, wire a rule to the test signal, verify, swap back.</div>
<div class="grid" id="grid"></div>
<div id="status"></div>
<script>
let signals={};
const TOKEN=localStorage.getItem('engine_token')||'';
const HDR={'Content-Type':'application/json'};
if(TOKEN)HDR['Authorization']='Bearer '+TOKEN;

function poll(){
  fetch('/test').then(r=>r.json()).then(data=>{signals=data;render();
    document.getElementById('status').textContent='Updated '+new Date().toLocaleTimeString()})
    .catch(()=>{document.getElementById('status').textContent='Poll failed'});
  setTimeout(poll,2000)
}

function render(){
  const g=document.getElementById('grid');g.innerHTML='';
  const order=['bool','real','string','position'];
  const sorted=Object.entries(signals).sort((a,b)=>{
    const ai=order.indexOf(a[1].type),bi=order.indexOf(b[1].type);
    return ai!==bi?ai-bi:a[0].localeCompare(b[0])});
  sorted.forEach(([name,s])=>{
    const d=document.createElement('div');
    d.className='sig'+(s.active?' active':'');
    const short=name.replace('test.','');
    let valText='UNKNOWN';
    if(s.active){
      if(s.type==='position'&&s.value)valText=s.value.latitude.toFixed(4)+', '+s.value.longitude.toFixed(4);
      else valText=JSON.stringify(s.value);
    }
    let ctrl='';
    if(s.type==='bool'){
      ctrl=boolCtrl(short,s);
    }else if(s.type==='real'){
      ctrl='<input type="number" step="any" id="in_'+short+'" placeholder="0.0">'
        +'<button class="btn btn-set" onclick="setReal(\\''+short+'\\')">Set</button>';
    }else if(s.type==='string'){
      ctrl='<input type="text" id="in_'+short+'" placeholder="value">'
        +'<button class="btn btn-set" onclick="setString(\\''+short+'\\')">Set</button>';
    }else if(s.type==='position'){
      ctrl='<input class="coord" type="number" step="any" id="lat_'+short+'" placeholder="lat">'
        +'<input class="coord" type="number" step="any" id="lon_'+short+'" placeholder="lon">'
        +'<button class="btn btn-set" onclick="setPos(\\''+short+'\\')">Set</button>';
    }
    if(s.active)ctrl+=' <button class="btn btn-clear" onclick="clr(\\''+short+'\\')">Clear</button>';
    d.innerHTML='<div class="top"><span class="name">'+name+'</span>'
      +'<span class="type '+s.type+'">'+s.type+'</span></div>'
      +'<div class="val'+(s.active?' known':'')+'">'+valText+'</div>'
      +'<div class="controls">'+ctrl+'</div>';
    g.appendChild(d)
  })
}

function boolCtrl(short,s){
  const on=s.active&&s.value===true;
  return '<div class="toggle '+(on?'on':'off')+'" onclick="setBool(\\''+short+'\\','+(!on)+')">'
    +'<div class="dot"></div></div>';
}

function post(short,value){
  fetch('/test/'+short,{method:'POST',headers:HDR,body:JSON.stringify({value:value,by:'test-bench-ui'})})
    .then(r=>{if(!r.ok)return r.json().then(j=>{alert(j.detail||'Failed')});setTimeout(poll,300)})
    .catch(e=>alert('Error: '+e))
}
function setBool(short,on){post(short,on)}
function setReal(short){const v=parseFloat(document.getElementById('in_'+short).value);
  if(isNaN(v)){alert('Enter a number');return}post(short,v)}
function setString(short){const v=document.getElementById('in_'+short).value;
  if(!v){alert('Enter a value');return}post(short,v)}
function setPos(short){
  const lat=parseFloat(document.getElementById('lat_'+short).value);
  const lon=parseFloat(document.getElementById('lon_'+short).value);
  if(isNaN(lat)||isNaN(lon)){alert('Enter lat and lon');return}
  post(short,{latitude:lat,longitude:lon})
}
function clr(short){
  fetch('/test/'+short,{method:'DELETE',headers:HDR})
    .then(r=>{if(!r.ok)return r.json().then(j=>{alert(j.detail||'Failed')});setTimeout(poll,300)})
    .catch(e=>alert('Error: '+e))
}
poll();
</script>
</body>
</html>
"""

_RELAY_TEST_HTML = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Relay Test</title>
<style>
:root{--bg:#1a1a2e;--card:#16213e;--on:#0f3;--off:#555;--txt:#e0e0e0;--border:#333;--probe:#f90}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--txt);padding:16px}
h1{font-size:1.3rem;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:10px;margin-top:12px}
.relay{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:12px;
  display:flex;justify-content:space-between;align-items:center;cursor:pointer;user-select:none;
  transition:border-color .2s}
.relay:active{border-color:#0066cc}
.relay.disabled{opacity:.4;cursor:not-allowed}
.relay.probe{border-color:var(--probe);opacity:.85}
.name{font-size:.95rem;font-weight:600}
.meta{font-size:.75rem;color:#888;margin-top:2px}
.badge{font-size:.6rem;padding:1px 5px;border-radius:3px;margin-left:6px;vertical-align:middle}
.badge.probe-badge{background:var(--probe);color:#000}
.state{width:52px;height:28px;border-radius:14px;display:flex;align-items:center;padding:2px;
  transition:background .2s}
.state.on{background:var(--on)}
.state.off{background:var(--off)}
.dot{width:24px;height:24px;border-radius:50%;background:#fff;transition:transform .2s}
.state.on .dot{transform:translateX(24px)}
#status{font-size:.8rem;color:#888;margin-top:10px;text-align:right}
.suspend-bar{background:#2a1a00;border:1px solid #f90;border-radius:8px;padding:12px;margin-bottom:12px;
  display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
.suspend-bar.active{background:#3a0a00;border-color:#f33}
.suspend-bar .label{font-weight:600;font-size:.95rem}
.suspend-bar .info{font-size:.8rem;color:#ccc}
.suspend-bar input{background:var(--card);border:1px solid var(--border);border-radius:4px;color:var(--txt);
  padding:4px 8px;font-size:.85rem;width:110px}
.suspend-bar button{padding:6px 14px;border:none;border-radius:4px;font-size:.85rem;cursor:pointer;
  font-weight:600}
.suspend-bar .btn-suspend{background:#f90;color:#000}
.suspend-bar .btn-resume{background:#0a0;color:#fff}
</style>
</head>
<body>
<div id="app">
  <h1>Relay Test <button id="sortBtn" onclick="flipSort()" style="font-size:.75rem;padding:4px 10px;
    border:1px solid var(--border);border-radius:4px;background:var(--card);color:var(--txt);
    cursor:pointer;vertical-align:middle;margin-left:8px">Sort: Relay</button></h1>
  <div id="suspendBar" class="suspend-bar" style="display:none">
    <div>
      <div class="label" id="suspLabel">Engine Running</div>
      <div class="info" id="suspInfo"></div>
    </div>
    <div style="display:flex;align-items:center;gap:8px">
      <input type="password" id="suspPw" placeholder="Password" maxlength="20">
      <button class="btn-suspend" id="suspBtn" onclick="doSuspend()">Suspend</button>
    </div>
  </div>
  <div class="grid" id="grid"></div>
  <div id="status"></div>
</div>
<script>
let relays=[],sortBy='relay',susp={active:false};
const BASE=window.location.pathname.replace(/[/]ui$/,'');
function flipSort(){sortBy=sortBy==='relay'?'alpha':'relay';
  document.getElementById('sortBtn').textContent='Sort: '+(sortBy==='relay'?'Relay':'A-Z');render()}
function fmtRemaining(s){if(s<=0)return'';const h=Math.floor(s/3600),m=Math.floor((s%3600)/60);
  return (h?h+'h ':'')+(m?m+'m':'')+' remaining'}
function updateSuspendBar(){
  const bar=document.getElementById('suspendBar');bar.style.display='';
  const btn=document.getElementById('suspBtn'),lbl=document.getElementById('suspLabel'),
    info=document.getElementById('suspInfo');
  if(susp.active){bar.className='suspend-bar active';lbl.textContent='ENGINE SUSPENDED';
    info.textContent='Auto-resume: '+susp.auto_resume+' ('+fmtRemaining(susp.remaining_s)+')';
    btn.textContent='Resume';btn.className='btn-resume';btn.onclick=doResume}
  else{bar.className='suspend-bar';lbl.textContent='Engine Running';info.textContent='';
    btn.textContent='Suspend';btn.className='btn-suspend';btn.onclick=doSuspend}
}
function doSuspend(){const pw=document.getElementById('suspPw').value;if(!pw){alert('Enter password');return}
  fetch('/suspend',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password:pw,by:'relay-test-ui'})})
    .then(r=>{if(!r.ok)return r.json().then(j=>{alert(j.detail||'Failed')});
      document.getElementById('suspPw').value='';setTimeout(pollSuspend,300)})
    .catch(e=>alert('Error: '+e))}
function doResume(){const pw=document.getElementById('suspPw').value;if(!pw){alert('Enter password');return}
  fetch('/resume',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password:pw,by:'relay-test-ui'})})
    .then(r=>{if(!r.ok)return r.json().then(j=>{alert(j.detail||'Failed')});
      document.getElementById('suspPw').value='';setTimeout(pollSuspend,300)})
    .catch(e=>alert('Error: '+e))}
function pollSuspend(){fetch('/suspend').then(r=>r.json()).then(d=>{susp=d;updateSuspendBar()}).catch(()=>{})}
function chKey(c){
  const m=c.match(/^([A-Z]+)(\\d*)-(\\w)(\\d+)$/);
  if(!m)return [c,0];
  return [m[1]+(m[2]||'').padStart(2,'0'),parseInt(m[4]||'0')]
}
function sorted(arr){
  const s=arr.slice();
  if(sortBy==='alpha')return s.sort((a,b)=>a.function.localeCompare(b.function));
  return s.sort((a,b)=>{const A=chKey(a.ch),B=chKey(b.ch);
    return A[0]<B[0]?-1:A[0]>B[0]?1:A[1]-B[1]})
}
function poll(){
  fetch(BASE).then(r=>r.json()).then(data=>{relays=data;render();
    document.getElementById('status').textContent='Updated '+new Date().toLocaleTimeString()})
    .catch(()=>{document.getElementById('status').textContent='Poll failed'});
  pollSuspend();
  setTimeout(poll,2000)
}
function render(){
  const g=document.getElementById('grid');g.innerHTML='';
  sorted(relays).forEach(r=>{
    const active=r.testable||r.probe_ok;
    const d=document.createElement('div');
    d.className='relay'+(active?'':' disabled')+(r.probe_ok&&!r.testable?' probe':'');
    const cls=r['class'],ch=r.ch,circ=r.circuit;
    let meta=ch+' · '+cls+' · '+circ;
    if(r.held_by)meta+=' · held: '+r.held_by;
    if(r.no_test)meta+=' · NO TEST';
    const badge=r.probe_ok&&!r.testable?'<span class="badge probe-badge">PROBE</span>':'';
    d.innerHTML='<div><div class="name">'+r.function+badge+'</div><div class="meta">'+meta+'</div></div>'+
      '<div class="state '+(r.on?'on':'off')+'"><div class="dot"></div></div>';
    if(r.testable)d.onclick=()=>toggle(r.function,!r.on,false);
    else if(r.probe_ok)d.onclick=()=>toggle(r.function,!r.on,true);
    g.appendChild(d)
  })
}
function toggle(fn,on,probe){
  fetch(BASE,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({function:fn,on:on,by:'relay-test-ui',probe:!!probe})})
    .then(r=>{if(!r.ok)return r.json().then(j=>{alert(j.detail||'Failed')});
      setTimeout(poll,300)})
    .catch(e=>alert('Error: '+e))
}
poll();pollSuspend();
</script>
</body>
</html>
"""


async def serve(app: FastAPI, host: str, port: int, stop) -> None:
    import asyncio

    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", loop="none",
                                           lifespan="off"))
    task = asyncio.create_task(server.serve())
    await stop.wait()
    server.should_exit = True
    await task
