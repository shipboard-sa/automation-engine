"""
Purpose: Placeholder for the offshore bandwidth throttle. The router-specific actions are not included.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION - does nothing; write your own on_offshore / on_inshore for your network.
Architecture: adapter used by builtins/offshore_watch.py.
Invocation: imported by the engine.
"""
from __future__ import annotations


class OffshoreThrottle:
    def __init__(self, cfg: dict | None = None):
        self.dry_run = True
        self.fault = False

    def on_offshore(self) -> dict[str, bool]:
        return {}

    def on_inshore(self) -> dict[str, bool]:
        return {}

    def reconcile(self, offshore: bool) -> list[tuple[str, str, bool]]:
        return []
