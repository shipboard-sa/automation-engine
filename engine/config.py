"""
Purpose: Load and cross-check io_master.yml, signals.yml, rules.yml and engine.yml.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations
import logging
import re

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_log = logging.getLogger(__name__)

from .conditions import duration

ENGINE_SIGNALS = {"mode": 2.0, "fence.armed": 2.0, "fence.distance": 30.0, "night_watch": 2.0,
                  "fill.water_port": 2.0, "fill.water_stbd": 2.0, "fill.fuel_port": 2.0, "fill.fuel_stbd": 2.0,
                  "hot_water": 2.0, "aboard.tap": 2.0, "modbus.link": 5.0,
                  "restock.fridge": 2.0, "restock.engel": 2.0, "restock.fz_aft": 2.0, "restock.fz_fwd": 2.0,
                  "restock_no.fridge": 2.0, "restock_no.engel": 2.0, "restock_no.fz_aft": 2.0, "restock_no.fz_fwd": 2.0,
                  "modbus.E1": 5.0, "modbus.S4": 5.0, "modbus.S2": 5.0, "modbus.S3": 5.0, "modbus.S5": 5.0,
                  "watch.on": 2.0, "watch.prompt": 2.0, "watch.nudge": 2.0, "watch.alarm": 2.0,
                  "bedtime_energy.fire": 2.0, "bedtime_energy.projected_soc": 2.0, "bedtime_energy.hours_needed": 2.0,
                  "daily_log.fire": 2.0,
                  "bmscan_reset.failed": 2.0,
                  "mxinv.refused": 30.0, "mxinv.refused_last": 30.0,
                  "alert_hygiene.fire": 2.0, "alert_hygiene.summary": 2.0,
                  "alert_chain.fire": 2.0, "alert_chain.summary": 2.0,
                  "offshore.active": 600.0, "offshore.coast_nm": 600.0, "offshore.throttle_fault": 600.0,
                  "anchorzone.active": 5.0, "anchorzone.tier": 5.0, "anchorzone.text": 5.0, "anchorzone.data_ok": 5.0,
                  "sun.altitude": 5.0,
                  "test.bool_1": 10.0, "test.bool_2": 10.0, "test.bool_3": 10.0,
                  "test.real_1": 10.0, "test.real_2": 10.0, "test.real_3": 10.0, "test.real_4": 10.0,
                  "test.string_1": 10.0, "test.string_2": 10.0,
                  "test.position": 10.0}
TEST_SIGNALS = {
    "test.bool_1": "bool", "test.bool_2": "bool", "test.bool_3": "bool",
    "test.real_1": "real", "test.real_2": "real", "test.real_3": "real", "test.real_4": "real",
    "test.string_1": "string", "test.string_2": "string",
    "test.position": "position",
}
_SIG_KEYS = {"alr", "invert", "max_age", "path", "topic", "field", "url", "file", "period", "unit", "scale", "pending", "open", "note", "device", "part", "channel", "lan", "window", "dish", "glinet", "tailscale", "method", "stat", "derived", "parse"}
_PREFIX_SOURCE = {"sk.": "path", "cerbo.": "topic", "ssm.": "field", "net.": "url", "host.": "file", "cam.": "channel", "ais.": "alr", "crew.": "lan", "starlink.": "dish"}
_DISH_FIELDS = ("online", "state", "drop_rate", "obstructed", "alerts")
_REPO = Path(__file__).resolve().parent.parent.parent.parent
SPEC_IO_MASTER = _REPO / "spec" / "04-Interfaces" / "io_master.yml"


def _is_ipv4(text: str) -> bool:
    import ipaddress
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        return False


class ConfigError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("config rejected:\n  - " + "\n  - ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class SignalSpec:
    name: str
    source: str
    ref: str
    max_age: float
    period: float | None = None
    unit: str = ""
    scale: float = 1.0
    open: str = ""
    invert: bool = False
    device: str = ""
    part: str = ""
    window: float = 0.0
    method: str = ""
    stat: str = ""
    parse: str = ""


@dataclass
class Config:
    io_master: dict
    signals: dict[str, SignalSpec]
    rules: list[dict]
    engine: dict
    paths: dict[str, str] = field(default_factory=dict)
    history: list = field(default_factory=list)

    def pending_signals(self) -> list[SignalSpec]:
        return [s for s in self.signals.values() if s.source == "pending"]


def _read_yaml(path: Path, problems: list[str]) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        problems.append(f"missing file {path}")
    except yaml.YAMLError as e:
        problems.append(f"{path.name}: YAML error: {e}")
    return None


CIRCUIT_STATES = ("unassigned", "reserved", "unverified", "verified", "live")


def _all_io_rows(io_master: dict) -> list[dict]:
    return (io_master.get("relays") or []) + (io_master.get("inputs") or []) + (io_master.get("analog") or [])


def io_states(io_master: dict) -> dict[str, str]:
    out = {}
    for row in _all_io_rows(io_master):
        if row.get("function") and row["function"] != "spare":
            out[row["function"]] = row.get("state", "unverified")
    return out


def _check_io_states(io_master: dict, problems: list[str]) -> None:
    for row in _all_io_rows(io_master):
        st = row.get("state", "unverified")
        if st not in CIRCUIT_STATES:
            problems.append(f"io_master {row.get('ch')}: state must be one of {', '.join(CIRCUIT_STATES)} (got {st!r})")


def io_functions(io_master: dict) -> dict[str, str]:
    out = {}
    for row in _all_io_rows(io_master):
        if row.get("function") and row["function"] != "spare":
            out[row["function"]] = str(row["ch"])
    return out


def parse_signals(raw: Any, io_master: dict, problems: list[str]) -> dict[str, SignalSpec]:
    out: dict[str, SignalSpec] = {}
    if not isinstance(raw, dict) or not isinstance(raw.get("signals"), dict):
        problems.append("signals.yml: needs a top-level `signals:` mapping")
        return out
    funcs = io_functions(io_master)
    for name, body in raw["signals"].items():
        where = f"signals.yml {name}"
        if name in ENGINE_SIGNALS:
            problems.append(f"{where}: reserved - the engine writes it")
            continue
        if not isinstance(body, dict):
            problems.append(f"{where}: needs a mapping with at least max_age")
            continue
        extra = set(body) - _SIG_KEYS
        if extra:
            problems.append(f"{where}: unknown key(s) {sorted(extra)}")
        try:
            max_age = duration(body.get("max_age"))
            period = duration(body["period"]) if "period" in body else None
        except ValueError as e:
            problems.append(f"{where}: {e}")
            continue
        if max_age <= 0:
            problems.append(f"{where}: max_age must be > 0")
            continue
        if period is not None and max_age < 2 * period:
            problems.append(f"{where}: max_age {max_age:g}s < 2 x period {period:g}s - one late sample would read UNKNOWN")
        pending = bool(body.get("pending"))
        if pending and not str(body.get("open", "")).startswith("OQ-"):
            problems.append(f"{where}: pending signals must link the open question (open: OQ-nnn)")
        derived = bool(body.get("derived"))
        if name.startswith("io."):
            fn = name[3:]
            if fn not in funcs:
                if derived:
                    source, ref = "engine", ""
                elif not pending:
                    problems.append(f"{where}: {fn} is not an io_master function")
                    continue
                else:
                    source, ref = "pending", ""
            else:
                ch = funcs[fn]
                source = "cerbo" if ch.startswith("CERBO") else "modbus"
                ref = ch
        else:
            key = next((k for p, k in _PREFIX_SOURCE.items() if name.startswith(p)), None)
            if key is None:
                problems.append(f"{where}: name must start with io. / sk. / cerbo. / ssm. / net. / host. / cam. / ais. / crew. / starlink.")
                continue
            if key == "url" and "glinet" in body:
                key = "glinet"
            if key == "url" and "tailscale" in body:
                key = "tailscale"
            host_method = ""
            if key == "file" and "method" in body:
                host_method = str(body["method"])
                if host_method not in ("statvfs", "meminfo"):
                    problems.append(f"{where}: method must be statvfs or meminfo")
                    continue
                if not body.get("stat"):
                    problems.append(f"{where}: method {host_method} needs a `stat:` (which value to extract)")
                    continue
            source = {"path": "signalk", "topic": "cerbo", "field": "ssm", "url": "http", "file": "host",
                      "channel": "reolink", "alr": "nmea0183", "lan": "lan", "dish": "starlink",
                      "glinet": "glinet", "tailscale": "tailscale"}[key]
            ref = str(body.get(key) or "")
            if not ref and not host_method and not pending:
                problems.append(f"{where}: needs `{key}:` (or method: statvfs/meminfo, or pending: true + open: OQ-nnn)")
                continue
            if key == "url" and ref and not ref.startswith(("http://", "https://")):
                problems.append(f"{where}: url must start with http:// or https://")
                continue
            if key in ("url", "file", "channel", "lan", "dish", "glinet", "tailscale") and period is None:
                problems.append(f"{where}: {name.split('.')[0]}.* signals need a period (how often to check)")
                continue
            if key == "channel" and ref and not ref.isdigit():
                problems.append(f"{where}: channel must be the camera hub's channel number (0, 1, ...)")
                continue
            if key == "alr" and ref and ref not in ("active", "text"):
                problems.append(f"{where}: alr must be active (any AIS alarm on) or text (the active alarms' text)")
                continue
            if key == "dish" and ref and ref not in _DISH_FIELDS:
                problems.append(f"{where}: dish must be one of {' | '.join(_DISH_FIELDS)} (the Starlink dish's get_status)")
                continue
            if key == "lan" and ref and not _is_ipv4(ref):
                problems.append(f"{where}: lan must be the phone's reserved IPv4 address (e.g. 192.0.2.50)")
                continue
            if key == "file" and ref and not ref.startswith("/"):
                problems.append(f"{where}: file must be an absolute path on the engine's host (/sys/..., /proc/...)")
                continue
        if pending:
            source, ref = "pending", ""
        scale = body.get("scale", 1.0)
        if isinstance(scale, bool) or not isinstance(scale, (int, float)):
            problems.append(f"{where}: scale must be a number")
            continue
        invert = body.get("invert", False)
        if invert and not name.startswith("io."):
            problems.append(f"{where}: invert only applies to io.* signals (use scale elsewhere)")
        device = str(body.get("device", ""))
        if device and not name.startswith("sk."):
            problems.append(f"{where}: device only applies to sk.* signals")
        part = str(body.get("part", ""))
        if part and not name.startswith(("sk.", "net.")):
            problems.append(f"{where}: part only applies to sk.* / net.* signals")
        window = 0.0
        if "window" in body:
            if not name.startswith("crew."):
                problems.append(f"{where}: window only applies to crew.* signals")
            else:
                try:
                    window = duration(body["window"])
                except ValueError as e:
                    problems.append(f"{where}: {e}")
                    continue
                if period is not None and window < period:
                    problems.append(f"{where}: window {window:g}s < period {period:g}s - one missed answer would read away")
        method = str(body.get("method", ""))
        stat = str(body.get("stat", ""))
        parse = str(body.get("parse", ""))
        if parse:
            from .adapters.http_watch import PAGE_PARSERS
            if not name.startswith("net.") or part:
                problems.append(f"{where}: parse only applies to net.* signals without part")
            elif parse not in PAGE_PARSERS:
                problems.append(f"{where}: parse {parse!r} is not one of {sorted(PAGE_PARSERS)}")
        out[name] = SignalSpec(name, source, ref, max_age, period, str(body.get("unit", "")),
                               float(scale), str(body.get("open", "")), bool(invert), device, part, window,
                               method, stat, parse)
    return out


def _check_engine(eng: Any, signals: set[str], funcs: dict[str, str], problems: list[str]) -> dict:
    if not isinstance(eng, dict):
        problems.append("engine.yml: needs a mapping")
        return {}
    known = signals | set(ENGINE_SIGNALS)
    from .builtins.forward import parse_entry
    known = set(signals) | set(ENGINE_SIGNALS)
    ids = set()
    for k, row in enumerate(eng.get("forward") or []):
        try:
            e = parse_entry(row, known)
            if e.id in ids:
                problems.append(f"engine.yml forward[{k}]: duplicate id {e.id}")
            ids.add(e.id)
        except (ValueError, TypeError, AttributeError) as ex:
            problems.append(f"engine.yml forward[{k}]: {ex}")
    ann = eng.get("annunciation") or {}
    hb = eng.get("heartbeat") or {}
    mode = eng.get("mode") or {}
    for part, body, outkey in (("annunciation", ann, "output"), ("heartbeat", hb, "output")):
        if not body:
            problems.append(f"engine.yml: missing `{part}:`")
        elif part == "heartbeat" and body.get(outkey) is None:
            pass
        elif body.get(outkey) not in funcs:
            problems.append(f"engine.yml {part}: output {body.get(outkey)!r} is not an io_master function")
    if ann.get("ack_input") and ann["ack_input"] not in known:
        problems.append(f"engine.yml annunciation: ack_input {ann['ack_input']} is not a declared signal")
    for s in hb.get("requires") or []:
        if s not in known:
            problems.append(f"engine.yml heartbeat: requires {s} - not a declared signal")
    for k in ("rpm", "sog", "anchor_armed"):
        if mode.get(k) and mode[k] not in known:
            problems.append(f"engine.yml mode: {k} = {mode[k]} is not a declared signal")
    mt = eng.get("missed_tap")
    if mt is not None:
        if not isinstance(mt, dict):
            problems.append("engine.yml missed_tap: needs a mapping")
        else:
            if not (mode.get("rpm") and mode.get("sog")):
                problems.append("engine.yml missed_tap: needs mode: rpm and sog")
            for s in [mt.get("position"), *(mt.get("crew") or [])]:
                if s and s not in known:
                    problems.append(f"engine.yml missed_tap: {s} is not a declared signal")
            if not mt.get("crew"):
                problems.append("engine.yml missed_tap: crew must list the phones that allow leaving DOCK / ANCHOR")
            for k in ("sog", "anchor_distance_m"):
                v = mt.get(k)
                if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0):
                    problems.append(f"engine.yml missed_tap: {k} must be a number > 0")
            for k, d in (("for", "15s"), ("rearm", "60s")):
                try:
                    if duration(mt.get(k, d)) <= 0:
                        problems.append(f"engine.yml missed_tap: {k} must be > 0")
                except (ValueError, TypeError) as ex:
                    problems.append(f"engine.yml missed_tap {k}: {ex}")
    af = eng.get("ais_follow")
    if af is not None:
        if not isinstance(af, dict):
            problems.append("engine.yml ais_follow: needs a mapping")
        else:
            from .builtins.ais_follow import STATE_WORD
            from .builtins.mode import MODES
            if af.get("signal", "sk.ais_own_pos") not in known:
                problems.append("engine.yml ais_follow: signal is not a declared signal")
            for k, v in (af.get("status") or {}).items():
                if k not in MODES or (v is not None and v not in STATE_WORD):
                    problems.append(f"engine.yml ais_follow: status {k}: {v!r} - a mode and one of "
                                    f"{sorted(STATE_WORD)} or null")
            try:
                if duration(af.get("confirm", "20s")) <= 0:
                    problems.append("engine.yml ais_follow: confirm must be > 0")
            except (ValueError, TypeError) as ex:
                problems.append(f"engine.yml ais_follow confirm: {ex}")
    fl = eng.get("fill") or {}
    if fl:
        from .builtins.fill import TANKS
        for k, tk in (fl.get("tanks") or {}).items():
            if k not in TANKS:
                problems.append(f"engine.yml fill: tank {k!r} must be one of {list(TANKS)}")
            elif (tk or {}).get("signal") not in signals:
                problems.append(f"engine.yml fill: tank {k} signal {(tk or {}).get('signal')!r} is not a declared signal")
        wm = fl.get("watermaker") or {}
        if wm and wm.get("signal") not in signals:
            problems.append(f"engine.yml fill: watermaker signal {wm.get('signal')!r} is not a declared signal")
        for k in wm.get("tanks") or []:
            if k not in (fl.get("tanks") or {}):
                problems.append(f"engine.yml fill: watermaker tank {k!r} is not in fill.tanks")
    wk = eng.get("watchkeeper")
    if wk is not None:
        if not isinstance(wk, dict):
            problems.append("engine.yml watchkeeper: needs a mapping")
        else:
            from .builtins.mode import MODES
            if not isinstance(wk.get("enabled", True), bool):
                problems.append("engine.yml watchkeeper: enabled must be true or false")
            if wk.get("position") and wk["position"] not in signals:
                problems.append(f"engine.yml watchkeeper: position {wk['position']!r} is not a declared signal")
            if not set(wk.get("modes") or ["MOTOR", "SAIL"]) <= set(MODES):
                problems.append(f"engine.yml watchkeeper: modes must be from {list(MODES)}")
            try:
                p_, n_, a_ = (duration(wk.get(k, d)) for k, d in (("prompt", "15m"), ("nudge", "20m"), ("alarm", "25m")))
                if not 0 < p_ < n_ < a_:
                    problems.append("engine.yml watchkeeper: prompt < nudge < alarm, all > 0")
            except ValueError as ex:
                problems.append(f"engine.yml watchkeeper: {ex}")
    ta = eng.get("tap_aboard") or {}
    if ta:
        by = ta.get("by")
        if not isinstance(by, list) or not by or not all(isinstance(x, str) and x for x in by):
            problems.append("engine.yml tap_aboard: by must be a non-empty list of tap sources")
        try:
            if not duration(ta.get("hold", "2h")) > 0:
                problems.append("engine.yml tap_aboard: hold must be > 0")
        except ValueError as ex:
            problems.append(f"engine.yml tap_aboard: {ex}")
    hw = eng.get("hot_water") or {}
    for k in ("soc", "current"):
        if hw and hw.get(k) not in signals:
            problems.append(f"engine.yml hot_water: {k} = {hw.get(k)!r} is not a declared signal")
    if hw and hw.get("output", "water_heater_enable") not in funcs:
        problems.append(f"engine.yml hot_water: output {hw.get('output')!r} is not an io_master relay function")
    nw = eng.get("night_watch") or {}
    if nw:
        from .builtins.night_watch import parse_window
        try:
            parse_window(nw.get("window", "22:00-06:00"))
            duration(nw.get("nudge_after", "5m"))
        except ValueError as ex:
            problems.append(f"engine.yml night_watch: {ex}")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(nw.get("tz", "UTC"))
        except Exception:
            problems.append(f"engine.yml night_watch: unknown tz {nw.get('tz')!r} (IANA name, e.g. UTC)")
        if nw.get("cockpit") and nw["cockpit"] not in known:
            problems.append(f"engine.yml night_watch: cockpit = {nw['cockpit']} is not a declared signal")
    az = eng.get("anchor_zone")
    if az is not None:
        for k, default in (("position", "sk.position"), ("box", "net.anchor_watch")):
            if az.get(k, default) not in known:
                problems.append(f"engine.yml anchor_zone: {k} = {az.get(k, default)!r} is not a declared signal")
        for k in ("default_radius_m", "near_m", "move_m", "radius_change_m", "rearm_s", "period"):
            v = az.get(k, 1)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                problems.append(f"engine.yml anchor_zone: {k} must be a number > 0")
    alr = eng.get("ais_alr")
    if alr is not None:
        if not isinstance(alr, dict) or not str(alr.get("url", "tcp://")).startswith("tcp://"):
            problems.append("engine.yml ais_alr: url must be tcp://HOST:PORT (SignalK's 0183 output, :10110)")
        else:
            try:
                if duration(alr.get("window", "3m")) <= 0:
                    problems.append("engine.yml ais_alr: window must be > 0")
            except ValueError as ex:
                problems.append(f"engine.yml ais_alr window: {ex}")
    cams = eng.get("cameras")
    if cams is not None:
        if not isinstance(cams, dict) or not str(cams.get("hub", "")).startswith(("http://", "https://")):
            problems.append("engine.yml cameras: needs hub: https://<camera hub>")
        elif {"user", "password"} & set(cams):
            problems.append("engine.yml cameras: never put the login in a file - use user_env / password_env")
    fence = eng.get("fence") or {}
    if fence.get("position") and fence["position"] not in known:
        problems.append(f"engine.yml fence: position = {fence['position']} is not a declared signal")
    mb = eng.get("modbus")
    if mb is not None:
        if not isinstance(mb, dict) or not isinstance(mb.get("addresses"), dict):
            problems.append("engine.yml modbus: needs `addresses: {S4: 4, ...}`")
        else:
            addrs = mb["addresses"]
            for m, a in addrs.items():
                if isinstance(a, bool) or not isinstance(a, int) or not 1 <= a <= 247:
                    problems.append(f"engine.yml modbus: {m} address {a!r} must be 1..247")
            dup = {a for a in addrs.values() if list(addrs.values()).count(a) > 1}
            if dup:
                problems.append(f"engine.yml modbus: duplicate address(es) {sorted(dup)}")
            wp = mb.get("write_protect", [1])
            if not isinstance(wp, list) or not all(
                    (isinstance(x, int) and not isinstance(x, bool)) or
                    (isinstance(x, str) and re.fullmatch(r"S\d+-R[1-8]", x)) for x in wp):
                problems.append("engine.yml modbus: write_protect must list module addresses (1) or relays (\"S6-R7\")")
            if mb.get("transport", "rtu") not in ("tcp", "rtu"):
                problems.append("engine.yml modbus: transport must be tcp (LAN gateway) or rtu (HAT)")
            tp = mb.get("tcp_port", 502)
            if isinstance(tp, bool) or not isinstance(tp, int) or not 1 <= tp <= 65535:
                problems.append(f"engine.yml modbus: tcp_port {tp!r} must be 1..65535")
    ev = eng.get("events")
    if ev is not None:
        if not isinstance(ev, dict) or not str(ev.get("url", "")).startswith(("http://", "https://")):
            problems.append("engine.yml events: needs url: http(s)://...")
        elif "token" in ev:
            problems.append("engine.yml events: never put the token in a file - use token_env")
        push = (ev or {}).get("push") or {}
        if not isinstance(push, dict) or set(push) - {"kinds", "other"}:
            problems.append("engine.yml events.push: keys are kinds / other (rule events follow each rule's record:)")
        elif push.get("other", "log") not in ("handover", "log"):
            problems.append("engine.yml events.push.other must be handover or log")
        if isinstance(ev, dict) and "refused_window" in ev:
            try:
                ok = duration(ev["refused_window"]) > 0
            except ValueError:
                ok = False
            if not ok:
                problems.append("engine.yml events: refused_window must be a duration > 0 (e.g. 24h)")
    ch = eng.get("callhome")
    if ch is not None:
        if not isinstance(ch, dict):
            problems.append("engine.yml callhome: needs a mapping")
        else:
            if {"token", "key", "user"} & set(ch):
                problems.append("engine.yml callhome: never put a token or key in a file - use token_env / key_env")
            for i, r in enumerate(ch.get("recipients") or []):
                if not isinstance(r, dict) or not r.get("name") or not r.get("key_env"):
                    problems.append(f"engine.yml callhome.recipients[{i}]: needs name + key_env")
                elif r.get("min_severity", "ALARM") not in ("EMERGENCY", "ALARM", "NOTICE", "none"):
                    problems.append(f"engine.yml callhome.recipients[{i}]: min_severity must be EMERGENCY / ALARM / NOTICE / none")
                elif "key" in r:
                    problems.append(f"engine.yml callhome.recipients[{i}]: never put the key in a file - key_env")
            for k, lo, hi in (("retry", 30, 3600), ("expire", 60, 10800), ("poll", 5, 600)):
                v = ch.get(k)
                if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi):
                    problems.append(f"engine.yml callhome {k}: must be {lo}..{hi}")
        snd = ch.get("sounds") if isinstance(ch, dict) else None
        if snd is not None:
            import re as _re
            if not isinstance(snd, dict) or not set(snd) <= {"EMERGENCY", "ALARM", "NOTICE"} or not all(
                    isinstance(v, str) and _re.fullmatch(r"[a-z0-9_]{1,40}", v) for v in snd.values()):
                problems.append("engine.yml callhome sounds: {EMERGENCY|ALARM|NOTICE: <pushover sound name>}")
    api = eng.get("api")
    if api is not None:
        if not isinstance(api, dict) or "token" in api:
            problems.append("engine.yml api: needs a mapping, and the token only via token_env")
        else:
            p_ = api.get("port", 8200)
            if isinstance(p_, bool) or not isinstance(p_, int) or not 1 <= p_ <= 65535:
                problems.append(f"engine.yml api: port {p_!r} must be 1..65535")
    au = eng.get("audit")
    if au is not None:
        if not isinstance(au, dict) or set(au) - {"dsn_env", "queue", "host", "cap_mb"}:
            problems.append("engine.yml audit: keys are dsn_env / queue / host / cap_mb")
        elif "://" in str(au.get("dsn_env", "")) or "dsn" in au:
            problems.append("engine.yml audit: never put the DSN (it holds a password) in a file - name it in dsn_env")
        elif not str(au.get("queue", "var/audit-queue.sqlite")).endswith(".sqlite"):
            problems.append("engine.yml audit: queue must be a .sqlite file path")
        else:
            cap = au.get("cap_mb", 1024)
            if isinstance(cap, bool) or not isinstance(cap, int) or not 16 <= cap <= 8192:
                problems.append("engine.yml audit: cap_mb must be 16..8192")
    for k in ("period", "pulse"):
        if k in hb:
            try:
                duration(hb[k])
            except ValueError as e:
                problems.append(f"engine.yml heartbeat {k}: {e}")
    return eng


def load(data_dir: str | Path, io_master_path: str | Path | None = None) -> Config:
    d = Path(data_dir)
    iom = Path(io_master_path) if io_master_path else (d / "io_master.yml" if (d / "io_master.yml").exists()
                                                       else SPEC_IO_MASTER)
    problems: list[str] = []
    io_master = _read_yaml(iom, problems) or {}
    sig_raw = _read_yaml(d / "signals.yml", problems)
    rules = _read_yaml(d / "rules.yml", problems)
    if isinstance(rules, list):
        from .settings import SettingsStore
        _ss = SettingsStore(d.parent / "var" / "settings.sqlite")
        rules = _ss.resolve_yaml(rules)
        _ss.close()
    eng = _read_yaml(d / "engine.yml", problems)
    if problems:
        raise ConfigError(problems)
    _check_io_states(io_master, problems)
    signals = parse_signals(sig_raw, io_master, problems)
    from .catalog import parse_rules
    history = parse_rules((sig_raw or {}).get("history") if isinstance(sig_raw, dict) else None, problems)
    if not isinstance(rules, list):
        problems.append("rules.yml: must be a list of rule rows")
    eng = _check_engine(eng, set(signals), io_functions(io_master), problems)
    people = {r.get("name") for r in ((eng or {}).get("callhome") or {}).get("recipients") or []}
    for row in rules if isinstance(rules, list) else []:
        for n in ((row or {}).get("do") or {}).get("notify") or []:
            if n not in people:
                problems.append(f"rules.yml {row.get('id')}: notify {n!r} is not a callhome recipient in engine.yml")
    rs = (eng or {}).get("restock") or {}
    if rs:
        from .builtins.restock import BOXES
        ids = {(row or {}).get("id") for row in rules} if isinstance(rules, list) else set()
        for k in ("hold", "denied"):
            try:
                duration(rs.get(k, "2h"))
            except ValueError as ex:
                problems.append(f"engine.yml restock: {k}: {ex}")
        for k, bx in (rs.get("boxes") or {}).items():
            if k not in BOXES:
                problems.append(f"engine.yml restock: box {k!r} must be one of {list(BOXES)}")
                continue
            for rk in ("alarm_rule", "ask_rule"):
                if (bx or {}).get(rk) not in ids:
                    problems.append(f"engine.yml restock: box {k} {rk} {(bx or {}).get(rk)!r} is not a rules.yml id")
    if problems:
        raise ConfigError(problems)
    cfg = Config(io_master, signals, rules, eng,
                 {"io_master": str(iom), "data": str(d)}, history)
    _log_history_coverage(cfg)
    return cfg


def check_history_coverage(cfg: Config) -> list[tuple[str, str]]:
    if not cfg.history:
        return []
    uncovered: list[tuple[str, str]] = []
    for name, spec in cfg.signals.items():
        if spec.source == "pending":
            continue
        path = spec.ref if spec.source == "signalk" else f"automation.{name}"
        if not any(rule.matches(path) for rule in cfg.history):
            uncovered.append((name, path))
    for name in ENGINE_SIGNALS:
        path = f"automation.{name}"
        if not any(rule.matches(path) for rule in cfg.history):
            uncovered.append((name, path))
    return uncovered


def _log_history_coverage(cfg: Config) -> None:
    for sig_name, path in check_history_coverage(cfg):
        _log.warning("signal %s (path %s) has no history tier — it will not be recorded", sig_name, path)
