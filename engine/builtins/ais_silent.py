"""
Purpose: Placeholder. AIS transmit control is vendor specific and is not included in the public engine.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION - does nothing.
Architecture: rules engine built-in; keeps the interface engine/core.py expects.
Invocation: imported by the engine.
"""
from __future__ import annotations


class AisSilent:
    def __init__(self, cfg: dict | None = None, wall=None):
        self.confirm_signal = (cfg or {}).get("confirm_signal", "io.ais_silent")

    def set_silent(self, silent: bool) -> dict:
        return {"ok": False, "dry_run": True, "requested_silent": silent,
                "error": "AIS transmit control is not included in this build"}

    def confirm(self, table, now: float) -> dict:
        return {"confirmed": False, "reason": "not included in this build"}

    def view(self) -> dict:
        return {"available": False}
