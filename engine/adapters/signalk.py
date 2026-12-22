"""
Purpose: SignalK adapter: read sensor paths, publish engine state and alarms.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import time
from typing import Any, Callable

from ..config import Config

log = logging.getLogger("engine.signalk")

SEVERITY_STATE = {"EMERGENCY": "alarm", "ALARM": "warn", "NOTICE": "alert"}
ROLE_CODE = {"bench": 0, "standby": 1, "active": 2}
MODE_CODE = {"DOCK": 1, "ANCHOR": 2, "MOTOR": 3, "SAIL": 4, "AWAY": 5}
STATE_CODE = {"idle": 0, "pending": 1, "active": 2, "acked": 3}
KEEPALIVE = 60.0


ECHO_PATH = "automation.health.ready"
ECHO_TIMEOUT = 15.0
OWN_NOTES = "notifications.automation."
SETTLE = 120.0


def subscribe_message(cfg: Config) -> dict:
    subs = []
    pinned = {s.ref for s in cfg.signals.values() if s.source == "signalk" and s.device}
    for path, period in sorted(sk_paths(cfg).items()):
        ms = int((period or 1.0) * 1000)
        sub = {"path": path, "period": ms, "policy": "instant", "format": "delta"}
        if path not in pinned:
            sub["minPeriod"] = ms
        subs.append(sub)
    subs.append({"path": ECHO_PATH, "policy": "instant", "format": "delta"})
    subs.append({"path": f"{OWN_NOTES}*", "policy": "instant", "format": "delta"})
    if (cfg.engine or {}).get("forward"):
        subs.append({"path": "notifications.*", "policy": "instant", "format": "delta"})
    return {"context": "vessels.self", "subscribe": subs}


def sk_paths(cfg: Config) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for s in cfg.signals.values():
        if s.source == "signalk" and s.ref:
            p = out.get(s.ref)
            out[s.ref] = s.period if p is None else min(p, s.period or p)
    return out


class SignalKAdapter:
    def __init__(self, cfg: Config, engine, host_label: str = "", clock: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.engine = engine
        self.clock = clock
        self.by_path: dict[str, list[tuple[str, float, str, str]]] = {}
        for s in cfg.signals.values():
            if s.source == "signalk" and s.ref:
                self.by_path.setdefault(s.ref, []).append((s.name, s.scale, s.device, s.part))
        import socket
        self.label = host_label or socket.gethostname() or "engine"
        self.sent: dict[str, Any] = {}
        self.sent_at: dict[str, float] = {}
        self.meta_sent = False
        self.alarms_out: list[dict] = []
        self.stats = {"deltas_in": 0, "values_in": 0, "unknown_paths": 0, "deltas_out": 0, "connects": 0}
        self.first_sent_at: float | None = None
        self.echo_at: float | None = None
        self._warned = False
        self.extra: list[Callable[[], dict[str, Any]]] = []
        self.sk_notes: dict[str, str | None] = {}
        self._normal_sent: dict[str, float] = {}
        self._republish = True
        self._last_role: str | None = None
        self.connected_at: float | None = None

    def publish_ok(self, now: float) -> bool | None:
        if self.first_sent_at is None or now - self.first_sent_at < ECHO_TIMEOUT:
            return None if self.echo_at is None else True
        return self.echo_at is not None and self.echo_at >= self.first_sent_at

    def handle_delta(self, msg: dict, now: float | None = None) -> int:
        now = self.clock() if now is None else now
        n = 0
        self.stats["deltas_in"] += 1
        for upd in msg.get("updates") or []:
            src = upd.get("$source") or (upd.get("source") or {}).get("label", "")
            so = upd.get("source") or {}
            fwd_src = (f"n2k.{so['src']}" if so.get("type") == "NMEA2000" and so.get("src") not in (None, "")
                       else src)
            for v in upd.get("values") or []:
                if v.get("path") == ECHO_PATH:
                    self.echo_at = now
                    continue
                p = v.get("path", "")
                if p.startswith(OWN_NOTES):
                    val = v.get("value")
                    self.sk_notes[p[len(OWN_NOTES):]] = val.get("state") if isinstance(val, dict) else None
                if p.startswith("notifications.") and not p.startswith("notifications.automation."):
                    self.engine.fwd.update(p, v.get("value"), fwd_src, now)
                targets = self.by_path.get(v.get("path", ""))
                if not targets:
                    self.stats["unknown_paths"] += 1
                    continue
                for name, scale, device, part in targets:
                    if device and not fnmatch.fnmatchcase(fwd_src, device):
                        continue
                    val = v.get("value")
                    if isinstance(val, dict) and "state" in val and p.startswith("notifications."):
                        val = val["state"]
                    if part:
                        val = val.get(part) if isinstance(val, dict) else None
                        if val is None:
                            continue
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        val = val * scale
                    self.engine.table.update(name, val, now, f"signalk:{src}")
                    n += 1
        self.stats["values_in"] += n
        return n

    def _io_values(self, now: float) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name in self.engine.table.names():
            spec = self.cfg.signals.get(name)
            if spec and spec.source not in ("signalk", "pending"):
                r = self.engine.table.read(name, now)
                if r.known:
                    out[f"automation.{name}"] = r.value
        for fn, on in self.engine.image.items():
            out[f"automation.relay.{fn}"] = bool(on)
        st = self.engine.status(now)
        if st.get("mode"):
            out["automation.mode"] = st["mode"]
        out["automation.health.ready"] = bool(st["ready"])
        out["automation.health.healthy"] = bool(st["healthy"])
        out["automation.health.role"] = st.get("role", "")
        out.update(self._metrics(st, now))
        for more in self.extra:
            try:
                out.update({p: v for p, v in more().items() if p.startswith("automation.")})
            except Exception:
                log.exception("extra outbound values failed")
        return out

    def _metrics(self, st: dict, now: float) -> dict[str, float]:
        m: dict[str, float] = {}
        for fn, on in self.engine.image.items():
            m[f"automation.metrics.relay.{fn}"] = 1.0 if on else 0.0
        for name in self.engine.table.names():
            spec = self.cfg.signals.get(name)
            if spec and spec.source not in ("signalk", "pending"):
                r = self.engine.table.read(name, now)
                if r.known and isinstance(r.value, (bool, int, float)):
                    m[f"automation.metrics.{name}"] = float(r.value)
        m["automation.metrics.ready"] = 1.0 if st["ready"] else 0.0
        m["automation.metrics.healthy"] = 1.0 if st["healthy"] else 0.0
        m["automation.metrics.role"] = float(ROLE_CODE.get(st.get("role", ""), -1))
        m["automation.metrics.mode"] = float(MODE_CODE.get(st.get("mode") or "", 0))
        states = st.get("rules", {})
        for rid in (r["id"] for r in self.cfg.rules):
            m[f"automation.metrics.rule.{rid}"] = float(STATE_CODE.get(states.get(rid, "idle"), 0))
        alarms = st.get("alarms", [])
        m["automation.metrics.alarms.active"] = float(len(alarms))
        m["automation.metrics.alarms.unacked"] = float(sum(1 for a in alarms if not a["acked"]))
        return m

    def outbound(self, now: float | None = None) -> list[dict]:
        now = self.clock() if now is None else now
        msgs: list[dict] = []
        vals = self._io_values(now)
        if not self.meta_sent:
            msgs.append(self._meta(vals))
            self.meta_sent = True
        due = [(p, v) for p, v in vals.items()
               if self.sent.get(p, object()) != v or now - self.sent_at.get(p, -1e9) >= KEEPALIVE]
        if due:
            msgs.append(self._delta([{"path": p, "value": v} for p, v in due]))
            for p, v in due:
                self.sent[p], self.sent_at[p] = v, now
            if self.first_sent_at is None:
                self.first_sent_at = now
        if self.publish_ok(now) is False and not self._warned:
            self._warned = True
            log.error("SignalK is NOT accepting our deltas (no echo of %s in %.0fs) - write token missing, "
                      "expired or read-only? Alarms and io are not reaching SignalK.", ECHO_PATH, ECHO_TIMEOUT)
        if self.alarms_out:
            if getattr(self.engine, "role", "active") == "active":
                msgs.append(self._delta(self.alarms_out))
            self.alarms_out = []
        fix = self.reconcile(now)
        if fix:
            msgs.append(self._delta(fix))
        self.stats["deltas_out"] += len(msgs)
        return msgs

    def reconcile(self, now: float) -> list[dict]:
        eng = self.engine
        role = getattr(eng, "role", "active")
        if role != self._last_role:
            self._republish = self._republish or role == "active"
            self._last_role = role
        if role != "active":
            return []
        active = eng.ann.active
        out: list[dict] = []
        if self._republish:
            self._republish = False
            out += [self._note(a.rule, a.severity, a.message or a.rule, a.simulated)
                    for a in active.values() if a.severity in SEVERITY_STATE]
        for rid, state in sorted(self.sk_notes.items()):
            if state in (None, "normal", "nominal") or rid in active or not self._settled(rid, now):
                continue
            if now - self._normal_sent.get(rid, -1e9) < KEEPALIVE:
                continue
            self._normal_sent[rid] = now
            log.info("SignalK still shows %s%s '%s' but the engine has it clear - sending normal", OWN_NOTES, rid,
                     state)
            out.append({"path": f"{OWN_NOTES}{rid}", "value": {
                "state": "normal", "method": [], "message": f"{rid} not active in the rules engine (reconciled)"}})
        return out

    def _settled(self, rid: str, now: float) -> bool:
        from ..rules import State
        r = self.engine.rules.rules.get(rid)
        if r is None:
            return bool(self.engine.ready) or (self.connected_at is not None and now - self.connected_at >= SETTLE)
        if r.mode != "live":
            return True
        return r.last is not None and r.state is not State.PENDING

    @staticmethod
    def _note(rid: str, severity: str, message: str, simulated: bool) -> dict:
        return {"path": f"{OWN_NOTES}{rid}", "value": {
            "state": SEVERITY_STATE[severity], "method": ["visual", "sound"] if severity == "EMERGENCY" else ["visual"],
            "message": message + (" [SIMULATED]" if simulated else "")}}

    def on_event(self, ev) -> None:
        if ev.kind == "alarm" and ev.severity in SEVERITY_STATE:
            self.alarms_out.append(self._note(ev.source, ev.severity, ev.data.get("message") or ev.what, ev.simulated))
        elif ev.kind == "clear" and ev.severity in SEVERITY_STATE:
            self.alarms_out.append({"path": f"notifications.automation.{ev.source}",
                                    "value": {"state": "normal", "method": [], "message": ev.what}})

    def _delta(self, values: list[dict]) -> dict:
        return {"context": "vessels.self",
                "updates": [{"source": {"label": f"boat-automation-rules@{self.label}"}, "values": values}]}

    _META_DESC = {
        "io": "Modbus input (io_master)", "host": "host metric", "cam": "camera",
        "crew": "crew device", "net": "network device", "starlink": "Starlink",
        "cerbo": "Cerbo GX", "ais": "AIS alarm",
    }

    def _meta(self, vals: dict[str, Any]) -> dict:
        meta = []
        for p in vals:
            if p.startswith("automation.relay."):
                meta.append({"path": p, "value": {"description": f"relay {p[17:]} as commanded", "timeout": 120}})
            elif p.startswith("automation.metrics."):
                pass
            elif p.startswith("automation."):
                group = p.split(".")[1]
                desc = self._META_DESC.get(group, group)
                meta.append({"path": p, "value": {"description": f"{desc}: {p}", "timeout": 120}})
        meta.append({"path": "automation.mode", "value": {"description": "boat mode (WF-001)"}})
        return {"context": "vessels.self",
                "updates": [{"source": {"label": f"boat-automation-rules@{self.label}"}, "meta": meta}]}

    async def run(self, url: str, stop: asyncio.Event, token: str | None = None, wake: asyncio.Event | None = None,
                  period: float = 1.0) -> None:
        import websockets
        backoff = 1.0
        headers = {"Authorization": f"Bearer {token}"} if token else None
        while not stop.is_set():
            try:
                async with websockets.connect(stream_url(url), additional_headers=headers, open_timeout=5,
                                              ping_interval=20) as ws:
                    self.stats["connects"] += 1
                    self.meta_sent = False
                    self.sent.clear()
                    self.first_sent_at, self.echo_at, self._warned = None, None, False
                    self.sk_notes.clear()
                    self._normal_sent.clear()
                    self._republish, self.connected_at = True, self.clock()
                    backoff = 1.0
                    log.info("SignalK connected %s", url)
                    await ws.send(json.dumps(subscribe_message(self.cfg)))
                    try:
                        held = await asyncio.to_thread(fetch_own_notes, url, token)
                        for rid, state in held.items():
                            self.sk_notes.setdefault(rid, state)
                    except Exception as e:
                        log.warning("SignalK: could not read %s* (%s) - reconciling from deltas only", OWN_NOTES, e)
                    reader = asyncio.create_task(self._reader(ws, wake))
                    try:
                        while not stop.is_set() and not reader.done():
                            for m in self.outbound():
                                await ws.send(json.dumps(m))
                            try:
                                await asyncio.wait_for(stop.wait(), timeout=period)
                            except asyncio.TimeoutError:
                                pass
                    finally:
                        reader.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.engine.fwd.forget()
                log.warning("SignalK link down (%s: %s) - retry in %.0fs", type(e).__name__, e, backoff)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 30.0)

    async def _reader(self, ws, wake: asyncio.Event | None) -> None:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "updates" in msg:
                self.handle_delta(msg)


def api_url(url: str) -> str:
    u = url.split("/signalk/", 1)[0].rstrip("/")
    if u.startswith("ws"):
        u = "http" + u[2:]
    return u + "/signalk/v1/api/vessels/self/notifications/automation"


def parse_own_notes(doc: Any) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    if isinstance(doc, dict):
        for rid, leaf in doc.items():
            if isinstance(leaf, dict) and "value" in leaf:
                val = leaf["value"]
                out[rid] = val.get("state") if isinstance(val, dict) else None
    return out


def fetch_own_notes(url: str, token: str | None, timeout: float = 5.0) -> dict[str, str | None]:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(api_url(url), headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return parse_own_notes(json.loads(r.read().decode()))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        raise


def stream_url(url: str) -> str:
    u = url.rstrip("/")
    if u.startswith("http"):
        u = "ws" + u[4:]
    if "/signalk/v1/stream" not in u:
        u += "/signalk/v1/stream"
    return u + ("&" if "?" in u else "?") + "subscribe=none"


def metric_paths(cfg: Config) -> list[str]:
    relays = sorted({row["function"] for row in (cfg.io_master.get("relays") or []) if row.get("function")})
    sigs = sorted(n for n, s in cfg.signals.items() if s.source not in ("signalk", "pending"))
    return ([f"automation.metrics.relay.{f}" for f in relays] + [f"automation.metrics.{n}" for n in sigs]
            + [f"automation.metrics.{k}" for k in ("ready", "healthy", "role", "mode")]
            + [f"automation.metrics.rule.{r['id']}" for r in cfg.rules]
            + ["automation.metrics.alarms.active", "automation.metrics.alarms.unacked"])
