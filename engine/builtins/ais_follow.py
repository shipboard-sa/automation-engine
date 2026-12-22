"""
Purpose: Keep the AIS navigation status in step with the boat mode.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging

from ..conditions import duration
from ..signals import SignalTable
from .departure import NAV_STATUS, compose_status_vsd

log = logging.getLogger("engine.ais_follow")

STATE_WORD = {0: "motoring", 1: "anchored", 5: "moored", 8: "sailing"}


class AisFollow:
    def __init__(self, cfg: dict | None):
        cfg = cfg or {}
        self.enabled = bool(cfg)
        self.dry_run = bool(cfg.get("dry_run", True))
        self.serial_port: str = cfg.get("serial_port", "/dev/ttyAMA0")
        self.signal: str = cfg.get("signal", "sk.ais_own_pos")
        self.status: dict = dict(cfg.get("status") or NAV_STATUS)
        self.confirm = duration(cfg.get("confirm", "20s"))
        self.retries = int(cfg.get("retries", 2))
        self.pending: dict | None = None
        self.last: dict | None = None
        self._events: list[tuple[str, dict]] = []

    def _say(self, text: str, **data) -> None:
        self._events.append((text, data))

    def request(self, mode: str, by: str = "") -> None:
        if not self.enabled:
            return
        self.pending = None
        code = self.status.get(mode)
        if code is None:
            self._say(f"AIS status left as it is for {mode}", mode=mode)
            return
        if self.dry_run:
            sentence = compose_status_vsd(code).strip()
            self.last = {"mode": mode, "status": code, "result": "dry_run"}
            self._say(f"AIS status DRY RUN, would send {STATE_WORD[code]}: {sentence}", mode=mode, status=code,
                      sentence=sentence, by=by)
            return
        self.pending = {"mode": mode, "status": code, "by": by, "sent": None, "tries": 0}

    def _send(self, p: dict, now: float) -> None:
        sentence = compose_status_vsd(p["status"])
        p["sent"], p["tries"] = now, p["tries"] + 1
        try:
            with open(self.serial_port, "w") as f:
                f.write(sentence)
                f.flush()
        except OSError as exc:
            log.error("AIS status write failed: %s", exc)
            self._say(f"AIS status WRITE FAILED ({STATE_WORD[p['status']]}): {exc}", mode=p["mode"],
                      status=p["status"], error=str(exc))
            return
        self._say(f"AIS status SENT {STATE_WORD[p['status']]} (try {p['tries']}): {sentence.strip()}",
                  mode=p["mode"], status=p["status"], sentence=sentence.strip(), by=p["by"])

    def tick(self, table: SignalTable, now: float) -> None:
        p = self.pending
        if p is None:
            return
        if p["sent"] is None:
            self._send(p, now)
            return
        want = STATE_WORD[p["status"]]
        r = table.read(self.signal, now)
        fresh = r.known and not r.simulated and r.age is not None and r.age < now - p["sent"]
        if fresh and r.value == want:
            self.pending, self.last = None, {"mode": p["mode"], "status": p["status"], "result": "confirmed"}
            self._say(f"AIS status confirmed: {want}", mode=p["mode"], status=p["status"])
            return
        if now - p["sent"] < self.confirm:
            return
        if p["tries"] <= self.retries:
            self._send(p, now)
            return
        reads = r.value if r.known else "nothing"
        self.pending, self.last = None, {"mode": p["mode"], "status": p["status"], "result": "not_confirmed"}
        self._say(f"AIS status NOT confirmed after {p['tries']} sends: wanted {want}, the AIS reads {reads} - "
                  "set it on the AIS", mode=p["mode"], status=p["status"], reads=str(reads))

    def drain(self) -> list[tuple[str, dict]]:
        out, self._events = self._events, []
        return out

    def view(self) -> dict:
        return {"enabled": self.enabled, "dry_run": self.dry_run,
                "pending": dict(self.pending) if self.pending else None, "last": self.last}
