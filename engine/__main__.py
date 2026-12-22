"""
Purpose: Command line for the rules engine: check the data files, run the loop, manage the host's role.
Version: v2 (2026-12-21) - v2: --notify (Pushover, ntfy, SMS). v1 (2026-12-12) - first public release (a reduced runner; fewer adapters than on the boat).
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: builds engine.core.Engine from a data folder and starts engine.main.run plus the adapters asked for.
Invocation: python -m engine {check|run|role|promote|demote} --help
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from .config import ConfigError, load
from .core import Engine
from .main import JsonlLog, log_sink, run
from .roles import DEFAULT_FILE, RoleManager, demote, promote, read_role, set_role
from .roles import run as roles_run


def _build(args) -> Engine:
    return Engine(load(args.data, args.io_master), read_only_modules=set(args.read_only or []))


def cmd_check(args) -> int:
    try:
        eng = _build(args)
    except (ConfigError, ValueError, KeyError) as e:
        print(e)
        return 1
    live = [r.id for r in eng.rules.rules.values() if r.mode == "live"]
    print(f"OK  io_master: {eng.cfg.paths['io_master']}")
    print(f"    signals: {len(eng.cfg.signals)} declared")
    print(f"    rules: {len(eng.rules.rules)} ({len(live)} live, {len(eng.rules.rules) - len(live)} dry_run)")
    return 0


def cmd_run(args) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        eng = _build(args)
    except (ConfigError, ValueError, KeyError) as e:
        print(e)
        return 1
    state = Path(args.role_file).parent
    state.mkdir(parents=True, exist_ok=True)
    Path(args.status).parent.mkdir(parents=True, exist_ok=True)
    now = time.monotonic()
    eng.mode_file = str(state / "mode")
    eng.restore_mode(now)
    eng.night.file = str(state / "night_watch")
    eng.restore_night_watch(now)
    eng.fill.file = str(state / "fill")
    eng.fill.restore(now)
    eng.restock.file = str(state / "restock")
    eng.restock.restore()
    eng.watch.file = str(state / "watchkeeper")
    eng.restore_watch(now)
    eng.hot.file = str(state / "hot_water")
    eng.hot.restore(now)
    eng.tap.file = str(state / "tap_aboard")
    eng.tap.restore()
    eng.route_plan.file = str(state / "route_plan")
    eng.route_plan.restore()
    audit = JsonlLog(args.audit) if args.audit else None

    async def main():
        stop, wake = asyncio.Event(), asyncio.Event()
        mgr = RoleManager(args.role_file, 2.5 * eng.hb.period)
        eng.role = mgr.role
        bus, sink, hooks, tasks = None, log_sink, [], []
        if args.bus is not None:
            from .adapters.modbus_bus import ModbusBus, make_client, make_eth_clients
            mb = eng.cfg.engine.get("modbus") or {}
            bus = ModbusBus(eng.cfg, make_client(mb, args.bus or None, must_open=False), set(args.read_only or []),
                            writable=False, write_path=not mgr.fixed_bench, eth_clients=make_eth_clients(mb))
            sink, eng.bus = bus.sink, bus
            derive = eng.cfg.engine.get("analog_derive")
            if derive:
                from .adapters.analog_derive import DerivedSignals
                bus.derive = DerivedSignals(derive, audit_path=None)
            tasks.append(bus.run(eng, stop, wake))
        if args.watch:
            from .adapters.http_watch import HttpWatch
            tasks.append(HttpWatch(eng.cfg, eng).run(stop))
        if args.signalk is not None:
            from .adapters.signalk import SignalKAdapter
            sc = eng.cfg.engine.get("signalk") or {}
            url = args.signalk or sc.get("url") or "http://127.0.0.1:3000"
            sk = SignalKAdapter(eng.cfg, eng)
            hooks.append(sk.on_event)
            tasks.append(sk.run(url, stop, os.environ.get(sc.get("token_env", "")) or None))
        if args.notify:
            # Phone alerts: Pushover first, ntfy and SMS as backups (engine.yml callhome: / ntfy: / sms:, secrets
            # from the environment or a secrets file, never from engine.yml itself).
            from .adapters.notifier import CallHome, HttpPushover, from_config
            cc = eng.cfg.engine.get("callhome") or {}
            token, people = from_config(cc)
            if not token or not people:
                print("call-home: no Pushover token or recipients (engine.yml callhome: + secrets) - not started")
            else:
                Path("var").mkdir(exist_ok=True)
                chome = CallHome(people, HttpPushover(token), eng, retry=cc.get("retry", 60),
                                 expire=cc.get("expire", 3600), poll=cc.get("poll", 10),
                                 sound=cc.get("sound", "siren"), sounds=cc.get("sounds"),
                                 notify_clear=cc.get("notify_clear", True), ok_file="var/pushover_last_ok")
                sc = eng.cfg.engine.get("sms") or {}
                if sc:
                    from .adapters.sms_connector import SmsConnector, from_config as sms_from_config
                    sms_api, sms_people, sms_dry = sms_from_config(sc)
                    if sms_api and sms_people:
                        chome.sms = SmsConnector(sms_people, sms_api, dry_run=sms_dry)
                        print(f"call-home: SMS ({'DRY RUN' if sms_dry else 'LIVE'}) -> {', '.join(p.name for p in sms_people)}")
                hooks.append(chome.on_event)
                tasks.append(chome.run(stop))
                print(f"call-home: Pushover -> {', '.join(f'{p.name} (>= {p.min_severity})' for p in people)}")
                ntfy_pub = None
                nc = eng.cfg.engine.get("ntfy") or {}
                if nc:
                    from .adapters.ntfy_publisher import NtfyPublisher, from_config as ntfy_from_config
                    server_url, topic, ntfy_dry = ntfy_from_config(nc)
                    if topic:
                        ntfy_pub = NtfyPublisher(server_url, topic, dry_run=ntfy_dry)
                        tasks.append(ntfy_pub.run(stop))
                        print(f"ntfy: {'DRY RUN' if ntfy_dry else 'LIVE'} -> {server_url}/{topic}")
                    else:
                        print("ntfy: no topic configured (engine.yml ntfy: + $NTFY_TOPIC) - not started")
                from .adapters.delivery_outbox import DeliveryOutbox
                from .adapters.escalation import EscalationManager
                esc = EscalationManager(DeliveryOutbox("var/delivery-outbox.sqlite"), ntfy=ntfy_pub)
                hooks.append(esc.on_event)
                pending = esc.replay_pending()
                if pending:
                    print(f"escalation: {pending} undelivered alerts from the previous run")
        if args.api is not None:
            from .api import make_app, serve
            ac = eng.cfg.engine.get("api") or {}
            host, _, port = (args.api or f"{ac.get('host', '127.0.0.1')}:{ac.get('port', 8200)}").rpartition(":")
            host = host or "127.0.0.1"
            token = os.environ.get(ac.get("token_env", "ENGINE_API_TOKEN")) or None
            app = make_app(eng, token, night_token=os.environ.get("NIGHT_WATCH_TOKEN") or None)
            tasks.append(serve(app, host, int(port), stop))
            print(f"api: http://{host}:{port}  (writes {'enabled' if token else 'DISABLED - no token'})")
        print(f"role: {mgr.role}")
        tasks.append(roles_run(mgr, eng, bus, stop, status_path=args.status))
        record = (lambda kind, obj: audit(kind, obj)) if audit else None
        on_event = (lambda ev: [h(ev) for h in hooks]) if hooks else None
        tasks.append(run(eng, sink=sink, stop=stop, wake=wake, record=record, on_event=on_event))
        if args.seconds:
            async def timer():
                await asyncio.sleep(args.seconds)
                stop.set()
                wake.set()
            tasks.append(timer())
        await asyncio.gather(*tasks)

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    st = eng.status(time.monotonic())
    print(f"stopped. role={st['role']} ready={st['ready']} healthy={st['healthy']} mode={st['mode']}")
    if not st["ready"]:
        print("  waiting for: " + ", ".join(st["not_ready_because"]))
    return 0


def cmd_role(args) -> int:
    if args.action == "set":
        ok, msg = set_role(args.role_file, args.value or "")
        print(msg)
        return 0 if ok else 1
    print(f"role file {args.role_file}: {read_role(args.role_file)}")
    try:
        snap = json.loads(Path(args.status).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("running engine: no status snapshot")
        return 0
    print(f"last status {time.time() - snap.get('wall', 0):.0f}s ago: {snap['role']} ready={snap['ready']} "
          f"healthy={snap['healthy']} mode={snap['mode']}")
    return 0


def cmd_promote(args) -> int:
    ok, msg = promote(args.role_file)
    print(msg)
    return 0 if ok else 1


def cmd_demote(args) -> int:
    ok, msg = demote(args.role_file)
    print(msg)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="engine", description="rules engine - see the warning in README.md")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "run", "role", "promote", "demote"):
        sp = sub.add_parser(name)
        sp.add_argument("--role-file", default=DEFAULT_FILE, help="this host's role (active / standby / bench)")
        sp.add_argument("--status", default="var/status.json", help="running engine's status snapshot")
        if name == "role":
            sp.add_argument("action", nargs="?", choices=["set"])
            sp.add_argument("value", nargs="?", choices=["standby", "bench"])
        if name not in ("check", "run"):
            continue
        sp.add_argument("--data", default="data")
        sp.add_argument("--io-master", default=None)
        sp.add_argument("--read-only", nargs="*", help="modules the engine may not write")
        if name == "run":
            sp.add_argument("--seconds", type=float, default=None, help="stop after N seconds")
            sp.add_argument("--audit", default=None, help="append decisions + events as JSON lines")
            sp.add_argument("--bus", nargs="?", const="", default=None,
                            help="attach Modbus: alone = engine.yml modbus:, or a serial port or tcp://HOST[:502]")
            sp.add_argument("--signalk", nargs="?", const="", default=None,
                            help="attach SignalK: alone = engine.yml signalk.url, or http://HOST:3000")
            sp.add_argument("--watch", action="store_true", help="poll the net.* signals")
            sp.add_argument("--notify", action="store_true",
                            help="phone alerts: Pushover, with ntfy and SMS as backups (engine.yml callhome: / ntfy: / sms:)")
            sp.add_argument("--api", nargs="?", const="", default=None,
                            help="serve the HTTP API: alone = engine.yml api:, or HOST:PORT")
    args = p.parse_args(argv)
    return {"check": cmd_check, "run": cmd_run, "role": cmd_role,
            "promote": cmd_promote, "demote": cmd_demote}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
