"""
Purpose: The Engine object: signal table, rules, arbiter and built-ins, advanced by tick(now).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import copy
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import wallclock
from .arbiter import Arbiter, IoPolicy
from .builtins import AisFollow, AisSilent, AisVesselWatch, MissedTap, Annunciator, BilgeTracker, BmsCanReset, BlackboxSnapshot, BoatMode, ColregsWatch, DailyLogDigest, DeckAlarm, DepartureReadiness, DinghyAlarm, Forwarder, Heartbeat, RoutePlanStore, SlipFence
from .builtins.night_watch import NightWatch
from .builtins.fill import FillSessions
from .builtins.restock import AlarmUp, RestockWatch
from .builtins.expected import ExpectedMarks, Refused
from .builtins.hot_water import HotWater
from .builtins.tap_aboard import TapAboard
from .builtins.watchkeeper import Watchkeeper, solar_altitude
from .builtins.alert_chain import AlertChain
from .builtins.alert_hygiene import AlertHygiene
from .builtins.bedtime_energy import BedbedtimeEnergy
from .builtins.starlink_outage_log import StarlinkOutageLog
from .builtins.hours_feed import HoursFeed
from .builtins.offshore_watch import OffshoreWatch
from .builtins.true_wind_shadow import TrueWindShadow
from .builtins.anchor_zone import AnchorZoneWatch
from .conditions import Condition, Latch, duration
from .config import ENGINE_SIGNALS, Config
from .rules import Request, RuleSet, State, _walk
from .signals import SignalTable

log = logging.getLogger("engine.core")


EVENT_KINDS = ("alarm", "clear", "ack", "reset", "mode", "action", "health", "config", "simulate", "rule", "role",
               "callhome", "wan_transition", "starlink_outage", "blackbox", "bilge_tracker", "bmscan_reset", "colregs_watch", "daily_log", "alert_hygiene", "deck_alarm",
               "departure", "dinghy_alarm", "offshore", "route_plan", "ais_silent", "ais_vessel_watch", "anchor_zone")


@dataclass
class Event:
    time: float
    source: str
    what: str
    simulated: bool = False
    kind: str = "rule"
    severity: str | None = None
    data: dict = field(default_factory=dict)
    record: str | None = None
    ts: float = field(default_factory=wallclock.now)


@dataclass
class TickOut:
    writes: dict[str, bool] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)


def _split_reads(c: Condition, reads: set[str], watched: set[str]) -> None:
    from .conditions import All, Any_, For, Latch, Not, Stale
    if isinstance(c, Stale):
        watched.add(c.signal)
    elif isinstance(c, (All, Any_, Latch)):
        for p in c.parts:
            _split_reads(p, reads, watched)
    elif isinstance(c, (For, Not)):
        _split_reads(c.part, reads, watched)
    else:
        reads |= _cond_signals(c)


def _cond_signals(c: Condition | None) -> set[str]:
    if c is None:
        return set()
    try:
        return set(c.signals())
    except NotImplementedError:
        return set()


def _silent_is_stopped(spec, known: set[str]) -> dict[str, tuple[float, str | None]]:
    out: dict[str, tuple[float, str | None]] = {}
    body = (spec or {}).get("silent_is_stopped") or {}
    if not isinstance(body, dict):
        raise ValueError("engine.yml safe_start.silent_is_stopped: needs {<signal>: {after: <duration>, witness: <signal>}}")
    for sig, opts in body.items():
        opts = opts or {}
        extra = set(opts) - {"after", "witness", "note"}
        if sig not in known:
            raise ValueError(f"engine.yml safe_start.silent_is_stopped: {sig} is not a declared signal")
        if extra:
            raise ValueError(f"engine.yml safe_start.silent_is_stopped {sig}: unknown key(s) {sorted(extra)}")
        if "after" not in opts:
            raise ValueError(f"engine.yml safe_start.silent_is_stopped {sig}: needs after:")
        w = opts.get("witness")
        if w is not None and (w not in known or w == sig):
            raise ValueError(f"engine.yml safe_start.silent_is_stopped {sig}: witness {w!r} is not another declared signal")
        out[sig] = (duration(opts["after"]), w)
    return out


_FALLBACK_LAT, _FALLBACK_LON = 30.0, -90.1


def _sunset_deadline(now_mono: float, pos: tuple[float, float] | None) -> tuple[float, str]:
    lat, lon = pos if pos else (_FALLBACK_LAT, _FALLBACK_LON)
    wall = wallclock.now()
    dt = datetime.fromtimestamp(wall, tz=timezone.utc)
    n = (dt - datetime(2000, 1, 1, 12, 0, 0, tzinfo=timezone.utc)).days + (dt.hour + dt.minute / 60) / 24
    L = (280.460 + 0.9856474 * n) % 360
    g = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = math.radians(L + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.0000004 * n)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (6.697375 + 0.0657098242 * n + dt.hour + dt.minute / 60) % 24
    lmst = (gmst + lon / 15) % 24
    ha = math.degrees(lmst * math.pi / 12 - ra)
    lat_r = math.radians(lat)
    cos_h = (math.sin(math.radians(-0.833)) - math.sin(lat_r) * math.sin(dec)) / (math.cos(lat_r) * math.cos(dec))
    cos_h = max(-1.0, min(1.0, cos_h))
    h_set = math.degrees(math.acos(cos_h))
    solar_noon_utc = 12.0 - lon / 15
    sunset_utc_h = solar_noon_utc + h_set / 15
    sunset_today = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + sunset_utc_h * 3600
    if sunset_today < wall + 300:
        sunset_today += 86400
    offset_s = sunset_today - wall
    deadline = now_mono + offset_s
    hh = int(sunset_utc_h) % 24
    mm = int((sunset_utc_h % 1) * 60)
    label = f"{hh:02d}:{mm:02d} UTC"
    return deadline, label


class Engine:
    def __init__(self, cfg: Config, read_only_modules: set[str] | None = None):
        self.cfg = cfg
        self.table = SignalTable()
        for s in cfg.signals.values():
            self.table.define(s.name, s.max_age)
        for name, age in ENGINE_SIGNALS.items():
            self.table.define(name, age)
        known = set(self.table.names())
        e = cfg.engine
        ann, hb, md = e["annunciation"], e["heartbeat"], e.get("mode") or {}
        self.deck_alarm = DeckAlarm(e.get("deck_alarm"))
        self.dinghy_alarm = DinghyAlarm(e.get("dinghy_alarm"))
        bo: dict[str, set[str]] = {}
        pairs = [(ann["output"], "annunciation")]
        if hb.get("output"):
            pairs.append((hb["output"], "heartbeat"))
        pairs.extend(self.deck_alarm.outputs().items())
        pairs.extend(self.dinghy_alarm.outputs().items())
        bmscan_cfg = e.get("bmscan_reset") or {}
        bmscan_out = bmscan_cfg.get("output", "bmscan_reset")
        pairs.append((bmscan_out, "bmscan_reset"))
        for fn, owner in pairs:
            bo.setdefault(fn, set()).add(owner)
        self.arbiter = Arbiter(IoPolicy.from_io_master(cfg.io_master, read_only_modules), bo)
        self.rules = RuleSet(copy.deepcopy(cfg.rules), known)
        self.arbiter.validate(self.rules)
        self.ann = Annunciator(ann["output"], ann.get("sound_on", ["EMERGENCY", "ALARM"]))
        self.ack_input: str | None = ann.get("ack_input")
        self.hb = Heartbeat(hb.get("output"), duration(hb.get("period", "5s")), duration(hb.get("pulse", "1s")),
                            hb.get("requires") or [],
                            startup_grace_s=duration(hb.get("startup_grace", "0s")))
        self.mode = BoatMode(md.get("rpm"), md.get("sog"), md.get("anchor_armed"),
                             **{k: float(v)
                                for k, v in (md.get("thresholds") or {}).items()})
        self.missed_tap = MissedTap(e.get("missed_tap"), self.mode.rpm, self.mode.sog,
                                    motor_rpm=self.mode.motor_rpm)
        self.ais_follow = AisFollow(e.get("ais_follow"))
        self.fence = SlipFence((e.get("fence") or {}).get("position"))
        self.night = NightWatch(e.get("night_watch"))
        self.fill = FillSessions(e.get("fill"))
        self.restock = RestockWatch(e.get("restock"))
        self.expected = ExpectedMarks(e.get("expected"), known, wall=wallclock.now)
        self._expected_protected_rules = list((e.get("expected") or {}).get(
            "protected_rules", ["WF-305-SHED-START", "WF-305-SHED-HOUSE", "WF-305-REST-TEST"]))
        self._suppressed: dict[str, Request] = {}
        _bad = sorted({sig for d in self.expected.devices.values() for sig in d["signals"]} & self.expected_protected())
        if _bad:
            raise ValueError(f"engine.yml expected: device group(s) contain protected signal(s) {_bad}")
        hw = e.get("hot_water") or {}
        self.hot = HotWater(hw)
        self.hot_output: str = hw.get("output", "water_heater_enable")
        self.tap = TapAboard(e.get("tap_aboard"), wall=wallclock.now)
        crew_cfg = e.get("crew") or {}
        self.crew_names = [m["name"] for m in (crew_cfg.get("members") or []) if m.get("name")]
        self.watch = Watchkeeper(e.get("watchkeeper"), crew_names=self.crew_names, wall=wallclock.now)
        self.bedtime = BedbedtimeEnergy(e.get("bedtime_energy"), wall=wallclock.now)
        self.starlink_outage = StarlinkOutageLog(e.get("starlink_outage_log"), wall=wallclock.now)
        self.hours_feed = HoursFeed(e.get("hours_feed"), wall=wallclock.now)
        self.blackbox = BlackboxSnapshot(e.get("blackbox"), wall=wallclock.now)
        self.daily_log = DailyLogDigest(e.get("daily_log"), wall=wallclock.now)
        self.alert_hygiene = AlertHygiene(e.get("alert_hygiene"), wall=wallclock.now)
        self.alert_chain = AlertChain(e.get("alert_chain"), wall=wallclock.now)
        self.bilge_tracker = BilgeTracker(e.get("bilge_tracker"), wall=wallclock.now)
        self.departure = DepartureReadiness(e.get("departure"), wall=wallclock.now)
        self.ais_silent = AisSilent(e.get("ais_silent"), wall=wallclock.now)
        self.route_plan = RoutePlanStore(e.get("route_plan"), wall=wallclock.now)
        self.bmscan_reset = BmsCanReset(e.get("bmscan_reset"), wall=wallclock.now)
        self.offshore = OffshoreWatch(e.get("offshore_watch"), wall=wallclock.now)
        self.truewind = TrueWindShadow(e.get("true_wind_shadow"))
        self.anchor_zone = AnchorZoneWatch(e.get("anchor_zone"), wall=wallclock.now)
        self.colregs = ColregsWatch(e.get("colregs_watch"), wall=wallclock.now)
        self.ais_vessel_watch = AisVesselWatch(e.get("ais_vessel_watch"), wall=wallclock.now)
        self.daily_log.register_section(self.bilge_tracker)
        self.daily_log.register_section(self.alert_hygiene)
        self.daily_log.register_section(self.alert_chain)
        self.fwd = Forwarder.from_config(e.get("forward"), known)
        self.ready = False
        self.bus = None
        self.rule_armed: set[str] = set()
        self.loop_ok = True
        self.role = "standby"
        self.image: dict[str, bool] = {}
        self._ack_prev = False
        self._mode_prev: str | None = None
        self._pending: TickOut = TickOut()
        self.state_file: str | None = None
        self._state_saved: str = ""
        self._state_until: float | None = None
        self.told_file: str | None = None
        self._told_saved: set[str] = set()
        self._first_tick: float | None = None
        self.mode_file: str | None = None
        self.test_relays: dict[str, bool] = {}
        self.test_snapshot: dict[str, bool] = {}
        self._testing = False
        self._relay_test_writes: dict[str, bool] = {}
        self._crew_writes: dict[str, bool] = {}
        self._resettable: frozenset[str] = frozenset()
        self.silent_stopped = _silent_is_stopped(e.get("safe_start"), known)
        self._t0: float | None = None
        self._suspended = False
        self._suspend_until: float | None = None
        self._suspend_by: str = ""
        self._suspend_sunset_utc: str = ""
        self._test_bench: dict[str, Any] = {}

    def rule_needs(self, r) -> set[str]:
        pending = {s.name for s in self.cfg.pending_signals()}
        reads, watched = set(), set()
        for c in (r.cond, r.when):
            if c is not None:
                _split_reads(c, reads, watched)
        return reads - set(ENGINE_SIGNALS) - pending

    def needed_signals(self) -> set[str]:
        need: set[str] = set()
        for r in self.rules.rules.values():
            if r.mode == "live":
                need |= self.rule_needs(r)
        return need

    def settled(self, sig: str, now: float) -> bool:
        if self._t0 is None:
            self._t0 = now
        r = self.table.read(sig, now)
        if r.known:
            return True
        if sig in self.expected.marks:
            return True
        spec = self.silent_stopped.get(sig)
        if spec is None:
            return False
        after, witness = spec
        if witness and not self.table.read(witness, now).known:
            return False
        silent_for = now - self._t0 if r.age is None else r.age
        return silent_for >= after

    def not_ready_because(self, now: float) -> list[str]:
        return sorted(s for s in self.needed_signals() if not self.settled(s, now))

    def waiting_rules(self, now: float) -> dict[str, list[str]]:
        out = {}
        for rid, r in self.rules.rules.items():
            if r.mode != "live" or rid in self.rule_armed:
                continue
            if not (r.sets or r.after_unacked or r.inhibits):
                self.rule_armed.add(rid)
                continue
            missing = sorted(s for s in self.rule_needs(r) if not self.settled(s, now))
            if missing:
                out[rid] = missing
            else:
                self.rule_armed.add(rid)
        return out

    def note_tap(self, by: str) -> None:
        self.tap.note(by)

    def note_leaving(self, by: str) -> None:
        self.tap.leave(by)

    def ack(self, now: float, by: str = "") -> list[str]:
        if self._testing:
            self.end_test(now, f"ack by {by or '?'}", self._pending)
        rules = self.rules.ack_all()
        keys = self.ann.ack()
        if self.watch.acked(by, now=now):
            self._drain_watch(now, self._pending)
        self._pending.events.append(Event(now, "engine", f"ack by {by or '?'}: {', '.join(keys) or 'nothing new'}",
                                          kind="ack", data={"by": by, "acked": keys}))
        return sorted(set(rules) | set(keys))

    def reset(self, rule: str, now: float, by: str = "") -> None:
        reqs = self.rules.reset(rule)
        self._apply(self.arbiter.decide(reqs, self.rules, now), now, self._pending)
        self._pending.events.append(Event(now, rule, f"reset by {by or '?'}", kind="reset",
                                          data={"by": by}))

    def set_mode(self, mode: str, now: float, by: str = "") -> None:
        self.mode.set_manual(mode)
        self.missed_tap.tapped(mode, self.table, now)
        self.ais_follow.request(mode, by)
        self._pending.events.append(Event(now, "builtin:mode", f"manual {mode} by {by or '?'}",
                                          kind="mode", data={"mode": mode, "manual": True, "by": by}))
        self._save_mode(mode, by)

    def _latches(self, rule) -> list:
        if not rule.severity or rule.sets or rule.inhibits or rule.after_unacked:
            return []
        return [c for c in _walk(rule.cond) if isinstance(c, Latch)]

    def restore_state(self, now: float, max_age: float = 43200) -> None:
        import json, time as _t
        from pathlib import Path
        if not self.state_file or not Path(self.state_file).exists():
            return
        try:
            d = json.loads(Path(self.state_file).read_text())
            if _t.time() - float(d["at"]) > max_age:
                return
            for rid, indexes in d["latched"].items():
                nodes = self._latches(self.rules.rules[rid]) if rid in self.rules.rules else []
                for i in indexes:
                    if i < len(nodes):
                        nodes[i].latched = True
            self.ann.remembered = {str(k): str(v) for k, v in d["acked"].items()}
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            return

    def _save_state(self, now: float) -> None:
        import json, time as _t
        from pathlib import Path
        if self._state_until is None:
            self._state_until = now + 3600
        for rid, rule in self.rules.rules.items():
            if rule.state is State.ACTIVE and rid in self.ann.acked:
                rule.state = State.ACKED
        if now > self._state_until:
            self.ann.remembered.clear()
        if not self.state_file:
            return
        acked = dict(self.ann.remembered)
        acked.update({r: a.severity for r, a in self.ann.active.items()
                      if r in self.ann.acked and a.severity != "EMERGENCY" and not a.simulated})
        latched = {rid: on for rid, rule in self.rules.rules.items()
                   if (on := [i for i, c in enumerate(self._latches(rule)) if c.latched and not c.latched_sim])}
        body = json.dumps({"acked": acked, "latched": latched}, sort_keys=True)
        if body == self._state_saved:
            return
        try:
            p = Path(self.state_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"at": _t.time(), "acked": acked, "latched": latched}))
            tmp.replace(p)
            self._state_saved = body
        except OSError:
            pass

    def restore_told(self) -> None:
        import json
        from pathlib import Path
        if not self.told_file or not Path(self.told_file).exists():
            return
        try:
            self.rules.told = set(json.loads(Path(self.told_file).read_text()))
        except (ValueError, TypeError, OSError):
            return
        self._told_saved = set(self.rules.told)

    def _forget_quiet_forwards(self, now: float) -> None:
        if self._first_tick is None:
            self._first_tick = now
        for key in [k for k in self.rules.told if ":" in k]:
            rid = key.rsplit("|", 1)[0]
            path = rid.split(":", 1)[1]
            if rid not in self.fwd.raised and rid not in self.fwd.alarm_since and \
                    (path in self.fwd.notes or now - self._first_tick > 600):
                self.rules.forget_told(rid)

    def _save_told(self) -> None:
        if not self.told_file or self.rules.told == self._told_saved:
            return
        import json
        from pathlib import Path
        try:
            p = Path(self.told_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(self.rules.told)))
            tmp.replace(p)
            self._told_saved = set(self.rules.told)
        except OSError:
            pass

    def _save_mode(self, mode: str, by: str) -> None:
        if self.mode_file:
            import json, time as _t
            from pathlib import Path
            p = Path(self.mode_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"mode": mode, "by": by, "at": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime())}))
            tmp.replace(p)

    def set_night_watch(self, armed: bool, now: float, by: str = "") -> None:
        self.night.set(armed, now, by)
        self._pending.events.append(Event(now, "builtin:night_watch",
                                          f"night watch {'ARMED' if armed else 'off'} by {by or '?'}", kind="mode",
                                          data={"night_watch": bool(armed), "by": by}))

    def set_fill(self, tank: str, on: bool, now: float, by: str = "") -> None:
        (self.fill.start if on else self.fill.stop)(tank, now, by)
        for text, data in self.fill.drain():
            self._pending.events.append(Event(now, "builtin:fill", text, kind="mode", data=data))

    def set_restock(self, box: str, answer: str, now: float, by: str = "", source: str = "") -> None:
        if box not in self.restock.boxes:
            raise KeyError(box)
        if answer != "no" and self.restock.boxes[box].get("alarm_rule") in self.ann.active:
            raise AlarmUp(box, self.restock.label(box))
        self.restock.mark(box, answer, by, source)
        for text, data in self.restock.drain():
            self._pending.events.append(Event(now, "builtin:restock", text, kind="mode", data=data))

    def restock_view(self) -> dict:
        active = set(self.ann.active)
        return self.restock.view(asking=active, alarming=active)

    def set_hot_water(self, on: bool, now: float, by: str = "") -> None:
        if on:
            self.hot.start(self.table, now, by)
        else:
            self.hot.stop(now, by)
        for text, data in self.hot.drain():
            self._pending.events.append(Event(now, "builtin:hot_water", text, kind="mode", data=data))

    def set_watch_roster(self, crew: str | None, now: float, by: str = "") -> None:
        self.watch.set_on_watch(crew, by)
        self._drain_watch(now, self._pending)

    def set_watch(self, action: str, now: float, by: str = "") -> None:
        if action == "start":
            self.watch.start(self.mode.current, by, now=now)
        elif action == "end":
            self.watch.end(by)
        elif action == "up":
            self.watch.im_up(by, now=now)
        else:
            raise ValueError(f"watch action {action!r} - start | end | up")
        self._drain_watch(now, self._pending)

    def restore_watch(self, now: float) -> bool:
        on = self.watch.restore(now)
        if on:
            self._pending.events.append(Event(now, "builtin:watch", f"watch timer restored (started by "
                                              f"{self.watch.started_by or '?'})", kind="mode",
                                              data={"watch": True, "restored": True}))
        return on

    def _drain_watch(self, now: float, out: "TickOut") -> None:
        for text, data in self.watch.drain():
            if data.get("watch_nudge_phone"):
                out.events.append(Event(now, "WF-602", text, kind="alarm", severity="NOTICE",
                                        data={"message": text, "notify": data.get("notify", []),
                                              "on_watch": data.get("on_watch")}))
            elif data.get("watch_nudge_clear"):
                out.events.append(Event(now, "WF-602", text, kind="clear", severity="NOTICE"))
            else:
                out.events.append(Event(now, "builtin:watch", text, kind="mode", data=data))

    def hot_water_view(self, now: float) -> dict:
        soc = self.hot._read(self.table, self.hot.soc_signal, now)
        return self.hot.view(now, bool(self.image.get(self.hot_output)), soc)

    def restore_night_watch(self, now: float) -> bool | None:
        armed = self.night.restore(now)
        if armed is not None:
            self._pending.events.append(Event(now, "builtin:night_watch",
                                              f"night watch {'ARMED' if armed else 'off'} restored (by {self.night.by or '?'})",
                                              kind="mode", data={"night_watch": armed, "restored": True}))
        return armed

    def restore_mode(self, now: float) -> str | None:
        if not self.mode_file:
            return None
        import json
        from pathlib import Path
        try:
            d = json.loads(Path(self.mode_file).read_text())
            self.mode.set_manual(d["mode"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self._pending.events.append(Event(now, "builtin:mode", f"manual {d['mode']} restored (tapped {d.get('at', '?')} by "
                                          f"{d.get('by') or '?'})", kind="mode",
                                          data={"mode": d["mode"], "manual": True, "restored": True}))
        return d["mode"]

    def simulate(self, signal: str, value, now: float, seconds: float, by: str = "") -> None:
        if not self._testing:
            self.test_snapshot = dict(self.image)
            self._pending.events.append(Event(now, "engine", "TEST started - relay states recorded: " + (", ".join(
                f"io.{f} {'ON' if v else 'OFF'}" for f, v in sorted(self.test_snapshot.items())) or "none written yet"
                " (all de-energised)"), simulated=True, kind="simulate", data={"snapshot": self.test_snapshot, "by": by}))
        self.table.simulate(signal, value, now, seconds, by)
        self._testing = True
        self._pending.events.append(Event(now, "engine", f"SIMULATE {signal}={value!r} for {seconds:g}s by {by or '?'}",
                                          simulated=True, kind="simulate",
                                          data={"signal": signal, "value": value, "seconds": seconds, "by": by}))

    def end_test(self, now: float, why: str, out: TickOut | None = None) -> None:
        out = out if out is not None else self._pending
        ended = sorted(self.table.simulating(now))
        for name in ended:
            self.table.end_simulation(name)
        tainted = [rid for rid, r in self.rules.rules.items() if r.simulated and r.state is not State.IDLE]
        for rid in tainted:
            self._apply(self.arbiter.decide(self.rules.reset(rid), self.rules, now), now, out)
        restored = []
        for fn, before in sorted(self.test_relays.items()):
            owner = self.arbiter.owners.get(fn)
            if owner and owner[0] in tainted:
                del self.arbiter.owners[fn]
            elif owner:
                continue
            if self.image.get(fn) != before:
                restored.append(f"io.{fn} {'ON' if before else 'OFF'}")
            self._write(fn, before, out)
        self.test_relays.clear()
        self._testing = False
        out.events.append(Event(now, "engine", f"TEST ended ({why}): {len(ended)} simulation(s) stopped, "
                                f"{len(tainted)} rule(s) reset, relays restored: {', '.join(restored) or 'none moved'}",
                                simulated=True, kind="simulate",
                                data={"ended": ended, "rules": tainted, "restored": restored, "why": why}))

    def set_test(self, name: str, value: Any, now: float, by: str = "") -> None:
        from .config import TEST_SIGNALS
        if name not in TEST_SIGNALS:
            raise KeyError(name)
        self._test_bench[name] = value
        self.table.update(name, value, now, "test-bench")
        self._pending.events.append(Event(now, f"api:{by}", f"TEST BENCH set {name}={value!r}",
                                          kind="test-bench", data={"name": name, "value": value, "by": by}))

    def clear_test(self, name: str, now: float, by: str = "") -> None:
        from .config import TEST_SIGNALS
        if name not in TEST_SIGNALS:
            raise KeyError(name)
        removed = self._test_bench.pop(name, None)
        self._pending.events.append(Event(now, f"api:{by}", f"TEST BENCH clear {name} (was {removed!r})",
                                          kind="test-bench", data={"name": name, "was": removed, "by": by}))

    def test_bench_view(self) -> dict:
        from .config import TEST_SIGNALS
        out = {}
        for name, typ in TEST_SIGNALS.items():
            active = name in self._test_bench
            out[name] = {"type": typ, "active": active}
            if active:
                out[name]["value"] = self._test_bench[name]
        return out

    def crew_toggle(self, function: str, on: bool, now: float, by: str = "") -> tuple[bool, str]:
        ok, reason = self.arbiter.crew_set(function, on, now, by)
        if ok:
            self._crew_writes[function] = on
            self._pending.events.append(Event(now, f"crew:{by}", f"CREW TOGGLE io.{function} "
                                              f"{'ON' if on else 'OFF'}", kind="action",
                                              data={"function": function, "on": on, "crew_toggle": True}))
        return ok, reason

    def relay_test(self, function: str, on: bool, now: float, by: str = "", probe: bool = False) -> tuple[bool, str]:
        ok, reason = self.arbiter.relay_test_set(function, on, now, by, probe=probe)
        if ok:
            self._relay_test_writes[function] = on
            self._pending.events.append(Event(now, f"api:{by}", f"RELAY TEST io.{function} "
                                              f"{'ON' if on else 'OFF'}", kind="action",
                                              data={"function": function, "on": on, "relay_test": True}))
        return ok, reason

    def receive_route_plan(self, plan: dict, by: str = "", now: float = 0) -> dict:
        result = self.route_plan.receive(plan)
        self._pending.events.append(Event(
            now, f"api:{by}", f"ROUTE PLAN received: {plan.get('route_name', '?')} -> {plan.get('destination', '?')}",
            kind="route_plan", data={"plan": plan, "signalk": result.get("signalk_writes", []), "by": by}))
        return result

    def send_departure_vsd_for(self, destination: str | None, eta_utc: str | None, pob: int | None,
                               nav_status: int | None = None, from_plan: bool = False,
                               by: str = "", now: float = 0) -> dict:
        plan = (self.route_plan._plan or {}) if from_plan else {}
        if from_plan and not plan:
            raise ValueError("no route plan is stored - generate a briefing in routing first")
        destination = destination or plan.get("destination")
        eta_utc = eta_utc or plan.get("eta")
        pob = pob or plan.get("pob")
        missing = [n for n, v in (("destination", destination), ("eta_utc", eta_utc), ("pob", pob)) if not v]
        if missing:
            raise ValueError("cannot send voyage data, missing: " + ", ".join(missing)
                             + (" (the stored plan has no people-on-board count)" if "pob" in missing and from_plan
                                else ""))
        result = self.send_departure_vsd(destination, eta_utc, int(pob), nav_status=nav_status, by=by, now=now)
        return {**result, "used": {"destination": destination, "eta": eta_utc, "pob": int(pob),
                                   "from_plan": from_plan, "route_name": plan.get("route_name")}}

    def send_departure_vsd(self, destination: str, eta_utc: str, pob: int,
                           nav_status: int | None = None, by: str = "",
                           now: float = 0) -> dict:
        sentence = self.departure.compose_vsd(
            destination, eta_utc, pob,
            nav_status=nav_status, mode=self.mode.current)
        result = self.departure.send_vsd(sentence)
        label = "DRY RUN" if result.get("dry_run") else "SENT"
        self._pending.events.append(Event(
            now, "builtin:departure", f"VSD {label}: {result['sentence']}",
            kind="departure", data={"vsd": result, "by": by}))
        return result

    def toggle_ais_silent(self, silent: bool, by: str = "", now: float = 0) -> dict:
        result = self.ais_silent.set_silent(silent)
        label = "DRY RUN" if result.get("dry_run") else "SENT"
        action = "SILENT ON" if silent else "SILENT OFF"
        self._pending.events.append(Event(
            now, "builtin:ais_silent", f"AIS {action} {label}",
            kind="ais_silent", data={"result": result, "by": by}))
        return result

    def relay_test_view(self, now: float) -> list[dict]:
        from .arbiter import SETTABLE
        out = []
        pol = self.arbiter.policy
        for f, k in sorted(pol.klass.items()):
            if k not in SETTABLE:
                continue
            owner_entry = self.arbiter.owners.get(f)
            circ = pol.circuit(f)
            no_test = f in pol.no_test
            ro = pol.module.get(f) in pol.read_only_modules
            testable = circ == "live" and not no_test and not ro
            probe_ok = not testable and not no_test and not ro and circ in ("unverified", "verified")
            out.append({
                "function": f, "class": k, "module": pol.module.get(f, "?"),
                "ch": pol.ch.get(f, "?"),
                "circuit": circ, "no_test": no_test,
                "on": self.image.get(f, False),
                "held_by": owner_entry[0] if owner_entry else None,
                "testable": testable,
                "probe_ok": probe_ok,
            })
        return out

    def suspend(self, now: float, by: str = "") -> tuple[bool, str, dict]:
        if self._suspended:
            return False, "already suspended", self.suspend_view()
        pos = self._last_position()
        sunset_mono, sunset_label = _sunset_deadline(now, pos)
        self._suspended = True
        self._suspend_until = sunset_mono
        self._suspend_by = by
        self._suspend_sunset_utc = sunset_label
        acked = self.ann.ack()
        self._pending.events.append(Event(now, f"api:{by}", f"ENGINE SUSPENDED until {sunset_label}",
                                          kind="action",
                                          data={"suspend": True, "until": sunset_label, "acked": acked}))
        return True, f"suspended until {sunset_label}", self.suspend_view()

    def resume(self, now: float, by: str = "") -> tuple[bool, str]:
        if not self._suspended:
            return False, "not suspended"
        self._suspended = False
        self._suspend_until = None
        self._pending.events.append(Event(now, f"api:{by}", "ENGINE RESUMED", kind="action",
                                          data={"suspend": False}))
        return True, "resumed"

    def suspend_view(self) -> dict:
        remaining = max(0, self._suspend_until - time.monotonic()) if self._suspend_until else 0
        return {"active": self._suspended, "by": self._suspend_by,
                "auto_resume": self._suspend_sunset_utc,
                "remaining_s": round(remaining)}

    def _last_position(self) -> tuple[float, float] | None:
        r = self.table.read("sk.position", 0)
        if r.known and isinstance(r.value, dict):
            lat, lon = r.value.get("latitude"), r.value.get("longitude")
            if lat is not None and lon is not None:
                return (float(lat), float(lon))
        return None

    def reload_rules(self, rows: list[dict], now: float) -> tuple[bool, str]:
        try:
            new = RuleSet(copy.deepcopy(rows), set(self.table.names()))
            self.arbiter.validate(new)
        except (ValueError, KeyError) as e:
            return False, f"rejected, running set unchanged: {e}"
        busy = sorted(new.changed_vs(self.rules) & self.rules.active_ids())
        kept = self._retire(busy, now)
        new.adopt(self.rules)
        self.rules = new
        msg = "ok"
        if busy:
            msg = f"ok (warning: active rule(s) {busy} reset: alarm cleared, outputs released"
            msg += "".join(f"; io.{f} kept for {r}" for f, r in sorted(kept.items())) + ")"
            log.warning("reload: %s", msg)
        self._pending.events.append(Event(now, "engine", f"rules reloaded ({len(new.rules)} rules)", kind="config",
                                          data={"reset": busy, "kept": kept} if busy else {}))
        return True, msg

    def _retire(self, rule_ids: list[str], now: float) -> dict[str, str]:
        requests = [q for rid in rule_ids for q in self.rules.reset(rid, "reset by rules reload")]
        kept: dict[str, str] = {}
        todo = []
        for q in requests:
            if q.kind == "release":
                f = q.payload["function"]
                heir = self.arbiter.handover(f, q.rule, self.rules, now, q.simulated)
                if heir:
                    kept[f] = heir
                    continue
            elif q.kind == "clear":
                q.payload["why"] = "rules reload"
            todo.append(q)
        self._apply(self.arbiter.decide(todo, self.rules, now), now, self._pending)
        return kept

    def liveness(self, now: float) -> dict:
        reasons: list[str] = []
        view = None
        if self.bus is not None:
            ok, why = self.bus.liveness(now)
            reasons += why
            view = self.bus.link_view(now)
        return {"ok": not reasons, "reasons": reasons, "modbus": view}

    def note(self, source: str, what: str, now: float, severity: str | None = None, data: dict | None = None) -> None:
        self._pending.events.append(Event(now, f"adapter:{source}", what, kind=source if source in EVENT_KINDS
                                          else "health", severity=severity, data=data or {}))

    def note_role(self, role: str, what: str, now: float, severity: str | None = None) -> None:
        self.role = role
        self._pending.events.append(Event(now, "engine:role", what, kind="role", severity=severity,
                                          data={"role": role}))

    def tick(self, now: float) -> TickOut:
        out, self._pending = self._pending, TickOut()
        for f, on in self._relay_test_writes.items():
            self._write(f, on, out)
        self._relay_test_writes.clear()
        for f, on in self._crew_writes.items():
            self._write(f, on, out)
        self._crew_writes.clear()
        for name, value in self._test_bench.items():
            self.table.update(name, value, now, "test-bench")
        if self._testing and not self.table.simulating(now):
            self.end_test(now, "timer", out)

        if self._suspended and self._suspend_until is not None and time.monotonic() >= self._suspend_until:
            self.resume(now, "sunset")
            out.events += self._pending.events
            self._pending.events = []

        switch = self.missed_tap.tick(self.table, self.mode.manual, now)
        for text, data in self.missed_tap.drain():
            out.events.append(Event(now, "builtin:missed_tap", text, kind="mode", data=data))
        if switch:
            self.mode.set_manual("MOTOR")
            self._save_mode("MOTOR", "missed tap")
            self.ais_follow.request("MOTOR", "missed tap")
        m = self.mode.tick(self.table, now)
        if m is not None:
            self.table.update("mode", m, now, "engine")
        if m != self._mode_prev and m is not None:
            out.events.append(Event(now, "builtin:mode", f"mode {self._mode_prev or '-'} -> {m}", kind="mode",
                                    data={"mode": m, "was": self._mode_prev}))
        self._mode_prev = m
        for sig, v in self.watch.tick(self.table, m, now).items():
            self.table.update(sig, v, now, "engine")
        self._drain_watch(now, out)
        if self.watch.fix is not None:
            alt = solar_altitude(self.watch.fix[0], self.watch.fix[1], self.watch.wall())
            self.table.update("sun.altitude", round(alt, 2), now, "engine")
        self.fence.tick(m, self.table, now)
        self.ais_follow.tick(self.table, now)
        for text, data in self.ais_follow.drain():
            out.events.append(Event(now, "builtin:ais_follow", text, kind="departure", data=data))
        for sig, v in self.offshore.tick(self.table, now).items():
            self.table.update(sig, v, now, "engine")
        for text, data in self.offshore.drain():
            out.events.append(Event(now, "builtin:offshore", text, kind="offshore", severity="LOG", data=data))
        self.truewind.tick(self.table, now)
        for sig, v in self.anchor_zone.tick(self.table, m, now).items():
            self.table.update(sig, v, now, "engine")
        for text, data in self.anchor_zone.drain():
            out.events.append(Event(now, "builtin:anchor_zone", text, kind="anchor_zone", severity="LOG", data=data))
        self.colregs.tick(self.table, now, boat_mode=m)
        for text, data, sev in self.colregs.drain():
            kind = "alarm" if sev in ("ALARM", "NOTICE") and not self.colregs.dry_run else "colregs_watch"
            out.events.append(Event(now, "WF-808-COLREGS", text, kind=kind, severity=sev, data=data))
        self.ais_vessel_watch.tick(self.table, now)
        for text, data, sev in self.ais_vessel_watch.drain():
            out.events.append(Event(now, "WF-809-AIS-VESSEL", text, kind="ais_vessel_watch", severity=sev, data=data))
        self.night.tick(self.table, now)
        self.table.update("night_watch", self.night.armed, now, "engine")
        for tank, on in self.fill.tick(self.table, now).items():
            self.table.update(f"fill.{tank}", on, now, "engine")
        for text, data in self.fill.drain():
            out.events.append(Event(now, "builtin:fill", text, kind="mode", data=data))
        for box, (held, denied) in self.restock.tick().items():
            self.table.update(f"restock.{box}", held, now, "engine")
            self.table.update(f"restock_no.{box}", denied, now, "engine")
        for text, data in self.restock.drain():
            out.events.append(Event(now, "builtin:restock", text, kind="mode", data=data))
        self.expected.tick(self.table, now)
        for text, data in self.expected.drain():
            out.events.append(Event(now, "builtin:expected", text, kind="mode", data=data))
        hot = self.hot.tick(self.table, now, bool(self.image.get(self.hot_output)))
        self.table.update("hot_water", hot, now, "engine")
        self.table.update("aboard.tap", self.tap.tick(), now, "engine")
        for text, data in self.hot.drain():
            out.events.append(Event(now, "builtin:hot_water", text, kind="mode", data=data))
        for sig, v in self.bedtime.tick(self.table, now).items():
            self.table.update(sig, v, now, "engine")
        self.starlink_outage.tick(self.table, now)
        for text, data in self.starlink_outage.drain():
            out.events.append(Event(now, "builtin:starlink_outage", text, kind="starlink_outage", data=data))
        self.bilge_tracker.tick(self.table, now)
        for text, data in self.bilge_tracker.drain():
            out.events.append(Event(now, "builtin:bilge_tracker", text, kind="bilge_tracker", severity="LOG", data=data))
        not_pulsed = ""
        for fn, on in self.bmscan_reset.tick(self.table, now).items():
            hold = "engine suspended (D-208)" if self._suspended and on else ""
            if self.arbiter.builtin_set("bmscan_reset", fn, on, now, hold=hold):
                self._write(fn, on, out)
            elif on:
                not_pulsed = self.arbiter.audit[-1].reason
        self.table.update("bmscan_reset.failed", self.bmscan_reset.failed, now, "engine")
        for text, data in self.bmscan_reset.drain():
            if not_pulsed and "stale_s" in data:
                text, data = f"{text} - NOT PULSED: {not_pulsed}", {**data, "not_pulsed": not_pulsed}
            sev = "ALARM" if data.get("failed") else "LOG"
            out.events.append(Event(now, "builtin:bmscan_reset", text, kind="bmscan_reset", severity=sev, data=data))
        self.hours_feed.tick(self.table, now)
        for text, data in self.hours_feed.drain():
            out.events.append(Event(now, "builtin:hours_feed", text, kind="health", data=data))
        self.blackbox.tick(self.ann.active, self, now)
        for text, data in self.blackbox.drain():
            out.events.append(Event(now, "builtin:blackbox", text, kind="blackbox", data=data))
        for sig, v in self.alert_hygiene.tick(self.table, now).items():
            self.table.update(sig, v, now, "engine")
        for text, data in self.alert_hygiene.drain():
            out.events.append(Event(now, "builtin:alert_hygiene", text, kind="alert_hygiene", severity="LOG", data=data))
        for sig, v in self.alert_chain.tick(self.table, now).items():
            self.table.update(sig, v, now, "engine")
        self.daily_log.tick(self.table, now)
        for text, data in self.daily_log.drain():
            out.events.append(Event(now, "builtin:daily_log", text, kind="daily_log", severity="LOG", data=data))
        if not self._suspended:
            da_events, da_writes = self.deck_alarm.tick(self.arbiter, now)
            for text in da_events:
                out.events.append(Event(now, "builtin:deck_alarm", text, kind="deck_alarm"))
            for fn, on in da_writes.items():
                self._write(fn, on, out)
            if self.dinghy_alarm.active():
                for sig in (self.dinghy_alarm._camera_signals or []):
                    r = self.table.read(sig, now)
                    if r.known and r.value is True:
                        self.dinghy_alarm.on_camera_detect()
                        break
            dng_events, dng_writes = self.dinghy_alarm.tick(self.arbiter, now)
            for text in dng_events:
                out.events.append(Event(now, "builtin:dinghy_alarm", text, kind="dinghy_alarm"))
            for fn, on in dng_writes.items():
                self._write(fn, on, out)

            if self.ack_input:
                r = self.table.read(self.ack_input, now)
                pressed = r.known and r.value is True
                if pressed and not self._ack_prev:
                    self.ack(now, "ack pushbutton")
                    out.events += self._pending.events
                    self._pending.events = []
                self._ack_prev = pressed

            waiting = self.waiting_rules(now)
            if not self.ready and not waiting:
                self.ready = True
                out.events.append(Event(now, "engine", "ready - all live-rule signals fresh", kind="health"))
            reqs = self._mask_requests(self.rules.tick(self.table, now, frozenset(waiting)), now)
            executed = self.arbiter.decide(reqs, self.rules, now)
            self._forget_quiet_forwards(now)
            self._save_told()
            self._save_state(now)
            self._apply(executed, now, out)
            self._apply(self.fwd.tick(self.table, now), now, out)

            ok = self.resettable()
            if ok != self._resettable:
                self._resettable = ok
                self.ann.seq += 1
            horns = self.ann.tick(self.arbiter, now)
            if horns is not None:
                self._write(self.ann.output, horns, out)
            beat, ev = self.hb.tick(self.arbiter, self.table, now, self.ready, self.loop_ok)
            if beat is not None:
                self._write(self.hb.output, beat, out)
            if ev:
                out.events.append(Event(now, "builtin:heartbeat", ev, kind="health",
                                        data={"healthy": self.hb.healthy, "reasons": self.hb.reasons}))
        for e in out.events:
            ev_dict = {"ts": e.ts, "kind": e.kind, "severity": e.severity,
                       "source": e.source, "what": e.what}
            self.daily_log.record_event(ev_dict)
            self.alert_hygiene.record_event(ev_dict)
        return out

    def _masked_rules(self, now: float) -> set[str]:
        masking = self.expected.masking(self.table, now)
        if not masking:
            return set()
        return {rid for rid, r in self.rules.rules.items() if r.severity != "EMERGENCY" and r.reads & masking}

    def _mask_requests(self, reqs: list[Request], now: float) -> list[Request]:
        masked = self._masked_rules(now)
        out: list[Request] = []
        for q in reqs:
            if q.kind == "alarm" and q.rule in masked:
                self._suppressed[q.rule] = q
                msg = (q.payload.get("message") or "").strip()
                out.append(Request("event", q.rule, {"what": f"masked (expected): {msg[:120]}"}, q.simulated))
            else:
                out.append(q)
        for rid, a in list(self.ann.active.items()):
            if rid in masked and not a.simulated:
                self._suppressed[rid] = Request("alarm", rid, {"severity": a.severity, "message": a.message, "notify": []})
                out.append(Request("clear", rid, {"severity": a.severity, "why": "masked (expected)"}))
        for rid, q in list(self._suppressed.items()):
            r = self.rules.rules.get(rid)
            if r is None or r.state not in (State.ACTIVE, State.ACKED):
                del self._suppressed[rid]
            elif rid not in masked:
                if not any(x.kind == "alarm" and x.rule == rid for x in out):
                    out.append(q)
                del self._suppressed[rid]
        return out

    def expected_protected(self) -> set[str]:
        prot = set(self.hb.requires)
        for rid in self._expected_protected_rules:
            r = self.rules.rules.get(rid)
            if r is not None:
                prot |= set(r.reads) | self.rule_needs(r)
        return prot

    def _emergency_reads(self) -> set[str]:
        out: set[str] = set()
        for r in self.rules.rules.values():
            if r.severity == "EMERGENCY":
                out |= set(r.reads)
        return out

    def _guard_expected(self, signals: list[str], target: str, confirm: str, token: str, excuse: bool = True) -> None:
        prot = self.expected_protected()
        bad = sorted(s for s in signals if s in prot)
        if bad:
            raise Refused(f"cannot be marked expected down (heartbeat-required or an OK-to-discharge rule input): {', '.join(bad)}")
        emerg = sorted(s for s in signals if s in self._emergency_reads())
        if excuse and emerg:
            if token == "box":
                raise Refused(f"read by an EMERGENCY rule ({', '.join(emerg)}): only the cockpit may excuse these, with the typed confirm")
            if confirm != target:
                raise Refused(f"read by an EMERGENCY rule ({', '.join(emerg)}): its alarm is never quieted, but excusing the input "
                              f"needs the typed confirm - send confirm = {target!r}")

    def set_expected(self, action: str, target: str, now: float, by: str = "", channel: str = "", why: str = "",
                     confirm: str = "", token: str = "full", low: float | None = None, high: float | None = None) -> dict:
        known = set(self.table.names())
        ex = self.expected
        ts0 = lambda sigs: {s: self.table.last_ts(s) for s in sigs}
        if action in ("mark", "unmark"):
            kind, sigs = ex.resolve(target, known)
            if action == "mark":
                self._guard_expected(sigs, target, confirm, token)
                done = ex.mark(sigs, by, channel, why, target, ts0(sigs))
            else:
                done = ex.unmark(sigs, by, "removed by a person")
            res = {"signals": done}
        elif action in ("scene_on", "scene_off"):
            if target not in ex.scenes:
                raise KeyError(target)
            if action == "scene_on":
                sigs = ex.scene_signals(target)
                self._guard_expected(sigs, target, confirm, token)
                done = ex.mark(sigs, by, channel, why, f"scene:{target}", ts0(sigs))
                ex.active_scenes[target] = {"since": ex.wall(), "by": by, "channel": channel,
                                            "marked": sorted(set(done) | set((ex.active_scenes.get(target) or {}).get("marked", [])))}
            else:
                mine = [s for s, m in ex.marks.items() if m.get("via") == f"scene:{target}"]
                done = ex.unmark(mine, by, f"scene {target} ended")
                ex.active_scenes.pop(target, None)
                ex._save()
            res = {"signals": done}
        elif action in ("preview_rule", "mark_rule"):
            r = self.rules.rules.get(target)
            if r is None:
                raise KeyError(target)
            absent = sorted(s for s in r.reads if s in known and s not in ENGINE_SIGNALS and s not in ex.marks
                            and not self.table.read(s, now).known)
            if not absent:
                raise ValueError(f"{target}: none of its inputs is absent - nothing is 'down' to mark (for a live reading "
                                 f"out of its usual range use a band)")
            if action == "preview_rule":
                prot = self.expected_protected()
                return {"rule": target, "would_mark": absent, "refused": sorted(s for s in absent if s in prot),
                        "emergency_rule": r.severity == "EMERGENCY", **self.expected_view(now)}
            self._guard_expected(absent, target, confirm, token)
            res = {"signals": ex.mark(absent, by, channel, why, f"rule:{target}", ts0(absent))}
        elif action in ("band", "band_clear"):
            if target not in known:
                raise KeyError(target)
            if action == "band":
                self._guard_expected([target], target, confirm, token, excuse=False)
                ex.mark_band(target, low, high, by, channel, why)
                res = {"signals": [target]}
            else:
                res = {"signals": [target] if ex.clear_band(target, by, "removed by a person") else []}
        else:
            raise ValueError("action must be mark, unmark, scene_on, scene_off, preview_rule, mark_rule, band or band_clear")
        for text, data in ex.drain():
            self._pending.events.append(Event(now, "builtin:expected", text, kind="mode", data=data))
        return {**res, **self.expected_view(now)}

    def expected_view(self, now: float) -> dict:
        v = self.expected.view(self.table, now)
        v["masked_rules"] = sorted(self._masked_rules(now))
        v["protected"] = sorted(self.expected_protected())
        return v

    def resettable(self) -> frozenset[str]:
        rs = self.rules.rules
        return frozenset(a for a in self.ann.active
                         if a in rs and rs[a].clear == "manual" and self.rules.reset_refusal(a) is None)

    def _apply(self, executed: list[Request], now: float, out: TickOut) -> None:
        self.ann.apply(executed, now)
        for q in executed:
            rec = self.rules.rules[q.rule].record if q.rule in self.rules.rules else None
            if q.kind in ("set", "release"):
                fn = q.payload["function"]
                on = q.payload["on"] if q.kind == "set" else False
                if q.simulated and q.kind == "set" and fn not in self.test_relays:
                    self.test_relays[fn] = self.test_snapshot.get(fn, False)
                self._write(fn, on, out)
                klass = self.arbiter.policy.klass.get(fn, "")
                out.events.append(Event(now, q.rule, f"{'SET' if q.kind == 'set' else 'RELEASE'} io.{fn} "
                                        f"{'ON' if on else 'OFF'} ({klass})", q.simulated, kind="action",
                                        data={"function": fn, "on": on, "class": klass}, record=rec))
            elif q.kind == "alarm":
                sev, msg = q.payload["severity"], (q.payload.get("message") or "").strip()
                what = msg if msg.split(" ", 1)[0] == sev else f"{sev} {msg}".strip()
                out.events.append(Event(now, q.rule, what,
                                        q.simulated, kind="alarm", severity=q.payload["severity"],
                                        data={"message": q.payload.get("message"),
                                              "notify": q.payload.get("notify") or [],
                                              **({"cause": q.payload["cause"]} if q.payload.get("cause") else {}),
                                              **({"quiet": True} if not q.simulated and f"{q.rule}|{sev}" in self.rules.told
                                                 else {})},
                                        record=rec))
                if not q.simulated:
                    self.deck_alarm.on_alarm(q.rule)
                    away = (self.dinghy_alarm._away_rule or "") in self.ann.active
                    self.dinghy_alarm.on_alarm(q.rule, away=away)
            elif q.kind == "clear":
                sev = q.payload.get("severity") or self.rules.rules[q.rule].severity
                why = f" ({q.payload['why']})" if q.payload.get("why") else ""
                out.events.append(Event(now, q.rule, f"{sev} cleared{why}", q.simulated, kind="clear", severity=sev,
                                        data={"cause": q.payload["cause"]} if q.payload.get("cause") else {},
                                        record=rec))
                if not q.simulated:
                    self.deck_alarm.on_clear(q.rule)
                    self.dinghy_alarm.on_clear(q.rule)
            elif q.kind == "event":
                out.events.append(Event(now, q.rule, q.payload.get("what", ""), q.simulated,
                                        data={"cause": q.payload["cause"]} if q.payload.get("cause") else {},
                                        record=rec))

    def _write(self, function: str, on: bool, out: TickOut) -> None:
        if self.image.get(function) != on:
            self.image[function] = on
            out.writes[function] = on

    def status(self, now: float) -> dict:
        return {
            "role": self.role,
            "ready": self.ready,
            "not_ready_because": [] if self.ready else self.not_ready_because(now),
            "rules_waiting": self.waiting_rules(now),
            "healthy": self.hb.healthy,
            "health_reasons": self.hb.reasons,
            "mode": self.mode.current,
            "mode_manual": self.mode.manual,
            "night_watch": self.night.view(),
            "fill": self.fill.view(self.table, now),
            "restock": self.restock_view(),
            "expected": self.expected_view(now),
            "hot_water": self.hot_water_view(now),
            "watch": self.watch.view(now),
            "starlink_outage": self.starlink_outage.view(),
            "alert_hygiene": self.alert_hygiene.view(),
            "alert_chain": self.alert_chain.view(),
            "daily_log": self.daily_log.view(),
            "deck_alarm": self.deck_alarm.view(),
            "bilge_tracker": self.bilge_tracker.view(),
            "departure": self.departure.view(),
            "missed_tap": self.missed_tap.view(),
            "ais_follow": self.ais_follow.view(),
            "ais_silent": self.ais_silent.view(),
            "colregs_watch": self.colregs.view(),
            "ais_vessel_watch": self.ais_vessel_watch.view(),
            "route_plan": self.route_plan.view(),
            "dinghy_alarm": self.dinghy_alarm.view(),
            "bmscan_reset": self.bmscan_reset.view(),
            "alarms": [{"rule": a.rule, "severity": a.severity, "message": a.message,
                        "acked": a.rule in self.ann.acked, "simulated": a.simulated,
                        "manual": a.rule in self.rules.rules and self.rules.rules[a.rule].clear == "manual",
                        "reset_ok": a.rule in self.rules.rules and self.rules.reset_refusal(a.rule) is None}
                       for a in self.ann.active.values()],
            "rules": {rid: r.state.value for rid, r in self.rules.rules.items() if r.state is not State.IDLE},
            "stale": self.table.stale(now),
            "relays": dict(self.image),
            "liveness": self.liveness(now),
            "suspended": self.suspend_view(),
            "test": {"active": self._testing, "simulating": self.table.simulating(now),
                     "relays_before": dict(self.test_snapshot) if self._testing else {},
                     "relays_moved": {f: {"before": b, "now": self.image.get(f)} for f, b in self.test_relays.items()}},
        }
