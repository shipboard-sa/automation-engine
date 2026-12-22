"""
Purpose: Roles (active / standby / bench): which engine may write relays.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Callable, Protocol

log = logging.getLogger("engine.roles")

ROLES = ("active", "standby", "bench")
DEFAULT_FILE = "var/role"


class BusView(Protocol):
    writable: bool
    foreign_at: float | None
    foreign_what: str
    write_path: bool

    @property
    def stats(self): ...


def read_role(path: str | Path) -> str:
    try:
        role = Path(path).read_text(encoding="utf-8").strip().lower()
    except FileNotFoundError:
        return "standby"
    if role not in ROLES:
        log.warning("role file %s says %r - treated as standby", path, role)
        return "standby"
    return role


def write_role(path: str | Path, role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(role + "\n", encoding="utf-8")
    os.replace(tmp, p)


def promote(path: str | Path) -> tuple[bool, str]:
    role = read_role(path)
    if role == "bench":
        return False, "REFUSED: this host is a bench (D-059) - a bench engine has no write path and cannot be promoted"
    if role == "active":
        return False, "already active"
    write_role(path, "active")
    return True, ("role file set to active. The running engine now watches the bus; it takes the relays only "
                  "after a quiet spell with no other engine writing (any other active engine must be demoted "
                  "or stopped first). Check with `engine role`.")


def demote(path: str | Path) -> tuple[bool, str]:
    role = read_role(path)
    if role != "active":
        return False, f"not active (role file says {role}) - nothing to do"
    write_role(path, "standby")
    return True, "role file set to standby: the running engine stops writing within a second"


def set_role(path: str | Path, role: str) -> tuple[bool, str]:
    if role not in ("standby", "bench"):
        return False, "role set takes standby or bench (use promote / demote for active)"
    now = read_role(path)
    if now == "active":
        return False, "REFUSED: host is active - demote it first"
    write_role(path, role)
    note = " - restart the engine for bench to take effect" if role == "bench" or now == "bench" else ""
    return True, f"role file set to {role}{note}"


class RoleManager:
    def __init__(self, path: str | Path, quiet: float):
        self.path = Path(path)
        self.quiet = float(quiet)
        self.fixed_bench = read_role(self.path) == "bench"
        self.role = "bench" if self.fixed_bench else "standby"
        self.since: float | None = None
        self.ok_since: float | None = None
        self.active_since: float | None = None
        self.reported_foreign: float | None = None
        self.note = ""
        self._ignored: str | None = None

    def _set(self, role: str, note: str) -> None:
        self.role, self.note = role, note

    def poll(self, now: float, bus: BusView | None) -> list[tuple[str, str | None]]:
        ev: list[tuple[str, str | None]] = []
        want = read_role(self.path)
        if self.fixed_bench:
            if want != "bench" and self._ignored != want:
                ev.append((f"role file now says {want}; ignored - a bench process stays bench until restarted", None))
            self._ignored = want if want != "bench" else None
            return ev
        if want != "active":
            if self.role in ("active", "promoting"):
                was = self.role
                self._set("standby", "demoted" if was == "active" else "promotion cancelled")
                ev.append((f"role {was} -> standby ({self.note}) - relay writes stopped", None))
            if bus is not None:
                bus.writable = False
            return ev
        if self.role == "standby":
            self._set("promoting", f"watching the bus for {self.quiet:g}s before taking it")
            self.since, self.ok_since = now, None
            ev.append((f"promotion started - {self.note}", None))
        if self.role == "promoting":
            link_ok = bus is None or bus.stats.link_ok
            if not link_ok:
                self.ok_since = None
            elif self.ok_since is None:
                self.ok_since = now
            if bus is not None and bus.foreign_at is not None and bus.foreign_at >= self.since:
                write_role(self.path, "standby")
                self._set("standby", f"promotion REFUSED: another master switched {bus.foreign_what} ON - "
                                     "demote or stop the other engine, then promote again")
                ev.append((self.note, "EMERGENCY"))
                bus.writable = False
                return ev
            if not link_ok:
                self.note = "promoting - waiting: not every Modbus module is answering"
            elif (now - self.since >= self.quiet and now - self.ok_since >= self.quiet
                  and (bus is None or bus.foreign_at is None or now - bus.foreign_at >= self.quiet)):
                self._set("active", "")
                self.active_since = self.reported_foreign = now
                ev.append((f"role ACTIVE - bus quiet for {self.quiet:g}s, relay writes enabled", None))
        if self.role == "active" and bus is not None:
            if bus.foreign_at is not None and (self.reported_foreign is None or bus.foreign_at > self.reported_foreign):
                self.reported_foreign = bus.foreign_at
                self.note = f"TWO MASTERS: another engine switched {bus.foreign_what} ON"
                ev.append((self.note + " - demote one of them (this engine stays active)", "EMERGENCY"))
        if bus is not None:
            bus.writable = self.role == "active"
        return ev

    def snapshot(self, now: float, bus: BusView | None) -> dict:
        return {"role": self.role, "role_file": read_role(self.path), "note": self.note,
                "fixed_bench": self.fixed_bench,
                "bus": None if bus is None else {
                    "writable": bus.writable, "link_ok": bus.stats.link_ok,
                    "foreign": bus.foreign_what or None,
                    "foreign_age_s": None if bus.foreign_at is None else round(now - bus.foreign_at, 1)}}


async def run(mgr: RoleManager, engine, bus: BusView | None, stop: asyncio.Event,
              clock: Callable[[], float] = time.monotonic, period: float = 0.5,
              status_path: str | Path | None = None) -> None:
    while not stop.is_set():
        now = clock()
        for text, sev in mgr.poll(now, bus):
            engine.note_role(mgr.role, text, now, sev)
        if status_path:
            try:
                st = engine.status(now)
                snap = {"wall": time.time(), **mgr.snapshot(now, bus),
                        **{k: st[k] for k in ("ready", "healthy", "mode", "alarms")}}
                p = Path(status_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(snap, default=str, indent=1), encoding="utf-8")
                os.replace(tmp, p)
            except OSError:
                log.exception("status snapshot not written")
        try:
            await asyncio.wait_for(stop.wait(), timeout=period)
        except asyncio.TimeoutError:
            pass
