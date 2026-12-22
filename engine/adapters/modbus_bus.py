"""
Purpose: Modbus RTU / TCP adapter: read inputs, write relays. THIS FILE SWITCHES REAL RELAYS.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Protocol

from ..config import Config

log = logging.getLogger("engine.modbus")


class Client(Protocol):

    def read_coils(self, address: int, *, count: int = 1, device_id: int = 1): ...
    def read_discrete_inputs(self, address: int, *, count: int = 1, device_id: int = 1): ...
    def read_input_registers(self, address: int, *, count: int = 1, device_id: int = 1): ...
    def write_coil(self, address: int, value: bool, *, device_id: int = 1): ...


@dataclass(frozen=True)
class Channel:
    function: str
    module: str
    kind: str
    index: int


def _is_eth_module(mod: str) -> bool:
    return mod.startswith("E") and mod[1:].isdigit()


def parse_channel(ch: str, function: str) -> Channel | None:
    mod, _, rest = ch.partition("-")
    if mod in ("CERBO", "SHELLY", "CC4") or not rest:
        return None
    max_ch = 16 if _is_eth_module(mod) else 8
    if rest.startswith("AI"):
        kind, prefix_len = "AI", 2
    elif rest.startswith("DI"):
        kind, prefix_len = "DI", 2
    elif rest.startswith("DO"):
        kind, prefix_len = "R", 2
    elif rest.startswith("R"):
        kind, prefix_len = "R", 1
    else:
        kind, prefix_len = "", 0
    num = rest[prefix_len:]
    if not kind or not num.isdigit() or not 1 <= int(num) <= max_ch:
        raise ValueError(f"io_master channel {ch!r} ({function}): expected {mod}-R<1-{max_ch}>, {mod}-DI<1-8> or {mod}-AI<1-8>")
    return Channel(function, mod, kind, int(num) - 1)


class NoWritePath(PermissionError):
    pass


class NoWriteClient:

    def __init__(self, inner: Client):
        self._inner = inner

    def read_coils(self, address: int, *, count: int = 1, device_id: int = 1):
        return self._inner.read_coils(address, count=count, device_id=device_id)

    def read_discrete_inputs(self, address: int, *, count: int = 1, device_id: int = 1):
        return self._inner.read_discrete_inputs(address, count=count, device_id=device_id)

    def read_input_registers(self, address: int, *, count: int = 1, device_id: int = 1):
        return self._inner.read_input_registers(address, count=count, device_id=device_id)

    def write_coil(self, address: int, value: bool, *, device_id: int = 1):
        raise NoWritePath(f"bench role: no write path (coil {address} unit {device_id})")

    def reset(self, why: str = "") -> None:
        r = getattr(self._inner, "reset", None)
        if r is not None:
            r(why)


class LinkDown(ConnectionError):
    pass


def is_transport_error(e: BaseException) -> bool:
    return isinstance(e, OSError) or type(e).__name__ == "ConnectionException"


class Link:

    def __init__(self, inner, name: str = "", *, backoff_min: float = 1.0, backoff_max: float = 15.0,
                 clock: Callable[[], float] = time.monotonic):
        self.inner, self.name = inner, name or type(inner).__name__
        self.backoff_min, self.backoff_max, self.clock = backoff_min, backoff_max, clock
        self.down_since: float | None = None
        self.retry_at = 0.0
        self.tried = False
        self.backoff = backoff_min
        self.last_error = ""
        self.losses = 0
        self.recoveries = 0

    def __getattr__(self, item):
        if item == "inner":
            raise AttributeError(item)
        return getattr(self.inner, item)

    @property
    def up(self) -> bool:
        return self.down_since is None

    def _mark_down(self, why: str, now: float) -> None:
        try:
            self.inner.close()
        except Exception:
            log.debug("modbus link close failed", exc_info=True)
        self.last_error = why
        if self.down_since is None:
            self.down_since = now
            self.losses += 1
            self.backoff = self.backoff_min
            log.warning("modbus link %s DOWN: %s - reconnecting by itself (backoff %g-%g s)", self.name, why,
                        self.backoff_min, self.backoff_max)
        else:
            self.backoff = min(self.backoff * 2, self.backoff_max)
        self.retry_at = now + self.backoff
        self.tried = False

    def reset(self, why: str = "no module answered") -> None:
        if self.down_since is not None and not self.tried:
            return
        self._mark_down(why, self.clock())

    def _do(self, method: str, *a, **kw):
        now = self.clock()
        if self.down_since is not None and now < self.retry_at:
            raise LinkDown(f"{self.name}: link down {now - self.down_since:.0f}s ({self.last_error}); "
                           f"next try in {self.retry_at - now:.1f}s")
        self.tried = True
        try:
            r = getattr(self.inner, method)(*a, **kw)
        except Exception as e:
            if not is_transport_error(e):
                raise
            self._mark_down(f"{type(e).__name__}: {e}", now)
            raise LinkDown(f"{self.name}: {type(e).__name__}: {e}") from e
        if self.down_since is not None and r is not None and not r.isError():
            log.warning("modbus link %s BACK after %.0f s (reconnected by itself, recovery %d)", self.name,
                        now - self.down_since, self.recoveries + 1)
            self.down_since, self.backoff, self.last_error = None, self.backoff_min, ""
            self.recoveries += 1
        return r

    def read_coils(self, address: int, *, count: int = 1, device_id: int = 1):
        return self._do("read_coils", address, count=count, device_id=device_id)

    def read_discrete_inputs(self, address: int, *, count: int = 1, device_id: int = 1):
        return self._do("read_discrete_inputs", address, count=count, device_id=device_id)

    def read_input_registers(self, address: int, *, count: int = 1, device_id: int = 1):
        return self._do("read_input_registers", address, count=count, device_id=device_id)

    def write_coil(self, address: int, value: bool, *, device_id: int = 1):
        return self._do("write_coil", address, value, device_id=device_id)

    def view(self, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        return {"up": self.up, "down_s": None if self.up else round(now - self.down_since, 1),
                "last_error": self.last_error or None, "losses": self.losses, "recoveries": self.recoveries}


@dataclass
class BusStats:
    cycles: int = 0
    last_cycle_s: float = 0.0
    errors: dict[str, int] = field(default_factory=dict)
    writes: int = 0
    refused: int = 0
    link_ok: bool = False
    foreign: int = 0
    reasserts: int = 0
    any_answer: bool = False
    silent_cycles: int = 0
    started_at: float | None = None
    last_cycle_at: float | None = None
    last_answer_at: float | None = None


class ModbusBus:
    def __init__(self, cfg: Config, client: Client, read_only_modules: set[str] | None = None,
                 *, writable: bool = False, write_path: bool = True,
                 eth_clients: dict[str, Client] | None = None):
        mb = cfg.engine.get("modbus") or {}
        self.write_path = write_path
        self.client = client if write_path else NoWriteClient(client)
        self._writable = False
        self.writable = writable
        self.last_coils: dict[str, list[bool]] = {}
        self.last_inputs: dict[str, list[bool]] = {}
        self.foreign_at: float | None = None
        self.foreign_what: str = ""
        self.addresses: dict[str, int] = {str(k): int(v) for k, v in (mb.get("addresses") or {}).items()}
        self.eth_clients: dict[str, Client] = {}
        if eth_clients:
            for mod, c in eth_clients.items():
                self.eth_clients[mod] = c if write_path else NoWriteClient(c)
        self._eth_modules: frozenset[str] = frozenset(self.eth_clients)
        wp = mb.get("write_protect", [1])
        self.write_protect: set[int] = {int(x) for x in wp if isinstance(x, int)}
        self.protected_coils: set[tuple[str, int]] = set()
        for x in wp:
            if isinstance(x, str):
                c = parse_channel(x, "write_protect")
                if c is None or c.kind != "R":
                    raise ValueError(f"write_protect {x!r}: expected a relay channel")
                self.protected_coils.add((c.module, c.index))
        self.read_only = set(read_only_modules or ())
        self.channels: dict[str, Channel] = {}
        for row in (cfg.io_master.get("relays") or []) + (cfg.io_master.get("inputs") or []) + (cfg.io_master.get("analog") or []):
            if row.get("function") in (None, "spare"):
                continue
            c = parse_channel(str(row["ch"]), row["function"])
            if c:
                self.channels[c.function] = c
        self._read_count: dict[str, dict[str, int]] = {}
        for c in self.channels.values():
            d = self._read_count.setdefault(c.module, {})
            d[c.kind] = max(d.get(c.kind, 0), c.index + 1)
        self.feeds: dict[str, Channel] = {}
        self.invert: dict[str, bool] = {}
        for s in cfg.signals.values():
            if s.source == "modbus" and s.name[3:] in self.channels:
                c = self.channels[s.name[3:]]
                if c.module not in self.addresses:
                    raise ValueError(f"{s.name}: module {c.module} has no Modbus address in engine.yml modbus.addresses")
                self.feeds[s.name] = c
                self.invert[s.name] = s.invert
        self.modules = sorted({c.module for c in self.feeds.values()} |
                              {c.module for c in self.channels.values() if c.kind == "R" and c.module in self.addresses})
        self.desired: dict[str, bool] = {}
        self.stats = BusStats()
        self._verify: dict[str, bool] = {}
        self._asserted: dict[str, bool] = {}
        self._failing: set[str] = set()
        self.checks: deque[dict] = deque(maxlen=1000)
        self.audit: Callable[..., None] | None = None
        self.audit_quiet: set[str] = set()
        self._link_noted = False
        self._eth_link_noted: dict[str, bool] = {}
        self._reassert_interval: float = float(mb.get("reassert_interval_s") or 30)
        self._last_reassert: float = 0.0
        self.derive = None

    @property
    def writable(self) -> bool:
        return self._writable

    @writable.setter
    def writable(self, on: bool) -> None:
        if on and not self.write_path:
            raise NoWritePath("bench role: this bus has no write path and can never become writable")
        self._writable = bool(on)

    def _client_for(self, module: str) -> Client:
        return self.eth_clients.get(module, self.client)

    def sink(self, writes: dict[str, bool]) -> None:
        for fn, on in writes.items():
            self.desired[fn] = on

    def _call(self, fn, *a, **kw):
        try:
            return fn(*a, **kw), False
        except NoWritePath:
            raise
        except Exception as e:
            down = is_transport_error(e)
            log.debug("modbus request failed: %s", e)
            return None, down

    def _write(self, fn: str, on: bool) -> bool:
        c = self.channels.get(fn)
        if c is None or c.kind != "R":
            log.error("write %s: not a relay on this bus", fn)
            self.stats.refused += 1
            return False
        addr = self.addresses.get(c.module)
        if self.is_protected(c) or c.module in self.read_only:
            log.warning("REFUSED write %s=%s: module %s addr %s is %s - dropped", fn, on, c.module, addr,
                        "read-only" if c.module in self.read_only else "write-protected")
            self.stats.refused += 1
            self.desired.pop(fn, None)
            return False
        r, _ = self._call(self._client_for(c.module).write_coil, c.index, on, device_id=addr)
        if r is None or r.isError():
            log.error("write %s=%s to %s addr %s failed: %s", fn, on, c.module, addr, r)
            return False
        self.stats.writes += 1
        return True

    def is_protected(self, c: Channel) -> bool:
        addr = self.addresses.get(c.module)
        return addr is None or addr in self.write_protect or (c.module, c.index) in self.protected_coils

    def _relay_name(self, module: str, index: int) -> str:
        for c in self.channels.values():
            if c.module == module and c.kind == "R" and c.index == index:
                return c.function
        return f"{module}-R{index + 1}"

    def cycle(self, now: float | None = None) -> dict[str, tuple[bool, str]]:
        t0 = time.monotonic()
        now = t0 if now is None else now
        coils: dict[str, list[bool]] = {}
        inputs: dict[str, list[bool]] = {}
        registers: dict[str, list[int]] = {}
        down_clients: set[int] = set()
        for m in self.modules:
            addr = self.addresses[m]
            client = self._client_for(m)
            ok = id(client) not in down_clients
            counts = self._read_count.get(m, {})
            if ok and "DI" in counts:
                cnt = counts["DI"]
                r, link_down = self._call(client.read_discrete_inputs, 0, count=cnt, device_id=addr)
                ok = r is not None and not r.isError()
                if ok:
                    inputs[m] = list(r.bits[:cnt])
                if link_down:
                    down_clients.add(id(client))
            if ok and "R" in counts:
                cnt = counts["R"]
                r, link_down = self._call(client.read_coils, 0, count=cnt, device_id=addr)
                ok = r is not None and not r.isError()
                if ok:
                    coils[m] = list(r.bits[:cnt])
                if link_down:
                    down_clients.add(id(client))
            if ok and "AI" in counts:
                cnt = counts["AI"]
                r, link_down = self._call(client.read_input_registers, 0, count=cnt, device_id=addr)
                ok = r is not None and not r.isError()
                if ok:
                    registers[m] = list(r.registers[:cnt])
                if link_down:
                    down_clients.add(id(client))
            self.stats.errors[m] = 0 if ok else self.stats.errors.get(m, 0) + 1
            if not ok and self.stats.errors[m] in (1, 20):
                log.warning("module %s (addr %s) not answering (%d)%s", m, addr, self.stats.errors[m],
                            " - link down" if id(client) in down_clients else "")
        self.stats.link_ok = all(self.stats.errors.get(m, 1) == 0 for m in self.modules)
        answered = bool(inputs or coils or registers)
        self.stats.any_answer = answered
        if self.stats.started_at is None:
            self.stats.started_at = now
        if answered:
            self.stats.silent_cycles, self.stats.last_answer_at = 0, now
        elif self.modules:
            self.stats.silent_cycles += 1
            if self.stats.silent_cycles in (1, 40) or self.stats.silent_cycles % 2400 == 0:
                log.warning("modbus: NO module answers (%s) - the transport / gateway, not one module (%d cycles)",
                            ", ".join(f"{m}@{self.addresses[m]}" for m in self.modules), self.stats.silent_cycles)
        rs485_modules = [m for m in self.modules if m not in self._eth_modules]
        if rs485_modules and all(self.stats.errors.get(m, 1) != 0 for m in rs485_modules):
            reset = getattr(self.client, "reset", None)
            if reset is not None:
                reset("no RS-485 module answered a whole cycle")
        for em, ec in self.eth_clients.items():
            if em in self.modules and self.stats.errors.get(em, 1) != 0:
                reset = getattr(ec, "reset", None)
                if reset is not None:
                    reset(f"{em} not answering")
        for m, bits in coils.items():
            if m in self.read_only or self.addresses[m] in self.write_protect:
                continue
            last = self.last_coils.get(m)
            if last is not None:
                for i, (was, is_) in enumerate(zip(last, bits)):
                    if is_ and not was:
                        self.foreign_at, self.foreign_what = now, f"{self._relay_name(m, i)} ({m}-R{i + 1})"
                        self.stats.foreign += 1
                        log.warning("FOREIGN WRITE: %s switched ON by another master", self.foreign_what)
                        fn = self._relay_name(m, i)
                        if fn not in self._failing:
                            self._check(m, i, fn if fn in self.channels else None, self.desired.get(fn), True,
                                        "foreign_write")
        fresh_fail: set[str] = set()
        for fn, want in list(self._verify.items()):
            c = self.channels[fn]
            del self._verify[fn]
            if c.module in coils:
                got = bool(coils[c.module][c.index])
                if got == want:
                    self._failing.discard(fn)
                    self._check(c.module, c.index, fn, want, got, "confirmed")
                elif fn not in self._failing:
                    self._failing.add(fn)
                    fresh_fail.add(fn)
                    self._check(c.module, c.index, fn, want, got, "mismatch")
            else:
                self._check(c.module, c.index, fn, want, None, "unreadable")
        if self._writable:
            for fn, on in list(self.desired.items()):
                c = self.channels.get(fn)
                if c is None or c.module not in coils:
                    continue
                was = bool(coils[c.module][c.index])
                if was != on and self._write(fn, on):
                    if self._asserted.get(fn) == on and (fn not in self._failing or fn in fresh_fail):
                        self._check(c.module, c.index, fn, on, was, "reasserted")
                    self._asserted[fn] = on
                    self._verify[fn] = on
                    coils[c.module][c.index] = on
        if self._writable and now - self._last_reassert >= self._reassert_interval:
            self._last_reassert = now
            for fn, on in list(self.desired.items()):
                c = self.channels.get(fn)
                if c is None or c.module not in coils:
                    continue
                self._write(fn, on)
            self.stats.reasserts += 1
        self.last_coils.update({m: list(b) for m, b in coils.items()})
        self.last_inputs.update({m: list(b) for m, b in inputs.items()})
        out: dict[str, tuple[bool | int, str]] = {}
        for name, c in self.feeds.items():
            src = f"modbus:{c.module}@{self.addresses[c.module]}"
            if c.kind == "AI":
                if c.module in registers:
                    out[name] = (registers[c.module][c.index], src)
            else:
                bank = inputs if c.kind == "DI" else coils
                if c.module in bank:
                    v = bool(bank[c.module][c.index])
                    out[name] = (v != self.invert[name], src)
        self.stats.cycles += 1
        self.stats.last_cycle_s = time.monotonic() - t0
        self.stats.last_cycle_at = now
        return out

    def liveness(self, now: float, *, stalled_s: float = 30.0, silent_s: float = 120.0) -> tuple[bool, list[str]]:
        st = self.stats
        if st.started_at is None:
            return True, []
        why = []
        if now - (st.last_cycle_at or st.started_at) > stalled_s:
            why.append(f"modbus bus stalled: no cycle for {now - (st.last_cycle_at or st.started_at):.0f}s")
        if self.modules and now - (st.last_answer_at or st.started_at) > silent_s:
            why.append(f"modbus: no module has answered for {now - (st.last_answer_at or st.started_at):.0f}s "
                       f"(transport {self.transport_name()})")
        return not why, why

    def _transport(self):
        return self.client._inner if isinstance(self.client, NoWriteClient) else self.client

    def transport_name(self) -> str:
        c = self._transport()
        if isinstance(c, Link):
            return c.name
        cp = getattr(c, "comm_params", None)
        host, port = getattr(cp, "host", None), getattr(cp, "port", None)
        return f"tcp://{host}:{port}" if host else str(port or type(c).__name__)

    def _eth_transport_name(self, module: str) -> str:
        c = self.eth_clients.get(module)
        if c is None:
            return self.transport_name()
        inner = c._inner if isinstance(c, NoWriteClient) else c
        if isinstance(inner, Link):
            return inner.name
        cp = getattr(inner, "comm_params", None)
        host, port = getattr(cp, "host", None), getattr(cp, "port", None)
        return f"tcp://{host}:{port}" if host else str(port or type(inner).__name__)

    def link_view(self, now: float) -> dict:
        c = self._transport()
        st = self.stats
        return {"transport": self.transport_name(), **(c.view() if isinstance(c, Link) else {}),
                "any_answer": st.any_answer, "silent_cycles": st.silent_cycles,
                "last_answer_age_s": None if st.last_answer_at is None else round(now - st.last_answer_at, 1),
                "modules_silent": sorted(m for m in self.modules if st.errors.get(m, 1) != 0)}

    def _check(self, module: str, index: int, function: str | None, expected: bool | None, observed: bool | None,
               result: str) -> None:
        if function in self.audit_quiet and result in ("confirmed", "unreadable"):
            return
        self.checks.append({"module": module, "channel": index + 1, "function": function, "expected": expected,
                            "observed": observed, "result": result})

    def take_checks(self) -> list[dict]:
        out = []
        while self.checks:
            out.append(self.checks.popleft())
        return out

    def _report(self, engine, now: float) -> None:
        for ck in self.take_checks():
            if self.audit is not None:
                try:
                    self.audit(**ck)
                except Exception:
                    log.exception("relay check not audited")
            relay = f"io.{ck['function'] or '?'} ({ck['module']}-R{ck['channel']})"
            note = getattr(engine, "note", None)
            if note and ck["result"] == "mismatch":
                note("modbus", f"relay readback MISMATCH: {relay} written {'ON' if ck['expected'] else 'OFF'}, reads "
                     f"{'ON' if ck['observed'] else 'OFF'} - the bus will re-assert it; if it repeats, look at the "
                     f"module's power and the relay itself", now, data={"relay_check": ck})
            elif note and ck["result"] == "foreign_write":
                note("modbus", f"FOREIGN WRITE: {relay} switched ON by another master on the bus", now,
                     data={"foreign_write": f"{ck['module']}-R{ck['channel']}", "relay_check": ck})

    def _link_signal(self, engine, now: float) -> None:
        table = getattr(engine, "table", None)
        st = self.stats
        rs485_modules = [m for m in self.modules if m not in self._eth_modules]
        rs485_answered = any(st.errors.get(m, 1) == 0 for m in rs485_modules) if rs485_modules else True
        if table is not None and "modbus.link" in table.names():
            table.update("modbus.link", rs485_answered, now, f"modbus:{self.transport_name()}")
        if table is not None:
            names = table.names()
            for m in self.modules:
                if f"modbus.{m}" in names:
                    src = f"modbus:{self._eth_transport_name(m)}" if m in self._eth_modules else f"modbus:{self.transport_name()}"
                    table.update(f"modbus.{m}", st.errors.get(m, 1) == 0, now, src)
        note = getattr(engine, "note", None)
        silent_for = 0.0 if rs485_answered else now - (st.last_answer_at or st.started_at or now)
        if not rs485_answered and silent_for >= 10.0 and not self._link_noted:
            self._link_noted = True
            if note:
                note("modbus", f"Modbus RS-485 TRANSPORT DOWN: no module answers ({', '.join(rs485_modules)}) through "
                     f"{self.transport_name()} for {silent_for:.0f}s - the gateway / LAN, not one module; the engine "
                     f"reconnects by itself", now, data={"modbus_link": self.link_view(now)})
        elif rs485_answered and self._link_noted:
            self._link_noted = False
            if note:
                note("modbus", f"Modbus RS-485 transport BACK: modules answer again through {self.transport_name()} "
                     f"(reconnected without a restart)", now, data={"modbus_link": self.link_view(now)})
        for em in self._eth_modules:
            if em not in self.modules:
                continue
            em_ok = st.errors.get(em, 1) == 0
            em_noted = self._eth_link_noted.get(em, False)
            if not em_ok and not em_noted:
                self._eth_link_noted[em] = True
                if note:
                    note("modbus", f"Modbus Ethernet module {em} NOT ANSWERING at {self._eth_transport_name(em)}; "
                         f"the engine reconnects by itself", now)
            elif em_ok and em_noted:
                self._eth_link_noted[em] = False
                if note:
                    note("modbus", f"Modbus Ethernet module {em} BACK at {self._eth_transport_name(em)}", now)

    async def run(self, engine, stop: asyncio.Event, wake: asyncio.Event | None = None,
                  clock: Callable[[], float] = time.monotonic, period: float = 0.25) -> None:
        prev: dict[str, bool] = {}
        while not stop.is_set():
            t0 = clock()
            fresh = await asyncio.to_thread(self.cycle, t0)
            now = clock()
            self._report(engine, now)
            self._link_signal(engine, now)
            changed = False
            for name, (v, src) in fresh.items():
                engine.table.update(name, v, now, src)
                changed |= prev.get(name) is not None and prev[name] != v
                prev[name] = v
            if self.derive is not None:
                changed |= self.derive.evaluate(engine.table, now)
            if changed and wake is not None:
                wake.set()
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(0.0, period - (clock() - t0)))
            except asyncio.TimeoutError:
                pass


def serial_client(port: str, baudrate: int = 9600, timeout: float = 0.1, must_open: bool = True):
    from pymodbus.client import ModbusSerialClient
    c = ModbusSerialClient(port, baudrate=baudrate, bytesize=8, parity="N", stopbits=1,
                           timeout=timeout, retries=0)
    if not c.connect():
        if must_open:
            raise ConnectionError(f"cannot open {port}")
        log.error("cannot open %s - bus reads as down until it opens (retried every cycle)", port)
    return c


def tcp_client(host: str, port: int = 502, timeout: float = 0.3):
    from pymodbus.client import ModbusTcpClient
    return ModbusTcpClient(host, port=port, timeout=timeout, retries=0)


def make_client(mb: dict, override: str | None = None, must_open: bool = True):
    target = override or ""
    if target.startswith("tcp://") or (not target and mb.get("transport", "rtu") == "tcp"):
        hostport = target[len("tcp://"):] if target else f"{mb.get('host') or ''}:{mb.get('tcp_port', 502)}"
        host, _, port = hostport.partition(":")
        if not host:
            raise ValueError("modbus transport tcp needs a gateway host (engine.yml modbus.host or --bus tcp://HOST)")
        return Link(tcp_client(host, int(port or 502), float(mb.get("timeout", 0.3))), f"tcp://{host}:{port or 502}",
                    backoff_max=float(mb.get("reconnect_max_s", 15)))
    port = target or mb.get("port")
    if not port:
        raise ValueError("modbus transport rtu needs a serial port (engine.yml modbus.port or --bus PORT)")
    return Link(serial_client(port, int(mb.get("baudrate", 9600)), must_open=must_open), str(port),
                backoff_max=float(mb.get("reconnect_max_s", 15)))


def make_eth_clients(mb: dict) -> dict[str, Link]:
    from pymodbus.client import ModbusTcpClient
    from pymodbus.framer import FramerType
    eth_cfg = mb.get("ethernet") or {}
    clients: dict[str, Link] = {}
    for mod, cfg in eth_cfg.items():
        host = cfg["host"]
        port = int(cfg.get("tcp_port", 502))
        timeout = float(cfg.get("timeout", 0.3))
        framer = FramerType.RTU if cfg.get("framer") == "rtu" else FramerType.SOCKET
        c = ModbusTcpClient(host, port=port, timeout=timeout, retries=0, framer=framer)
        clients[mod] = Link(c, f"tcp://{host}:{port}",
                            backoff_max=float(mb.get("reconnect_max_s", 15)))
    return clients
