"""
Purpose: Hold the current route plan and compare progress.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.request
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("engine.route_plan")


class RoutePlanStore:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] | None = None):
        import time
        cfg = cfg or {}
        self.wall = wall or time.time
        self.signalk_base: str = cfg.get("signalk_url", "http://127.0.0.1:3000").rstrip("/")
        token_env = cfg.get("token_env", "SIGNALK_TOKEN")
        self._sk_token: str | None = os.environ.get(token_env) if token_env else None
        self.file: str | None = None
        self._plan: dict | None = None
        self._sk_results: list[dict] = []

    def receive(self, plan: dict) -> dict:
        self._plan = {**plan, "received_at": self.wall()}
        self._save()
        sk = self._write_signalk(plan)
        return {"stored": True, "signalk_writes": sk}

    def view(self) -> dict:
        return {
            "plan": self._plan,
            "signalk_writes": self._sk_results[-3:] if self._sk_results else [],
        }

    def _write_signalk(self, plan: dict) -> list[dict]:
        results = []
        dest = plan.get("destination", "")
        eta = plan.get("eta", "")
        wps = plan.get("waypoints") or []
        last_wp = wps[-1] if wps else None

        if dest:
            results.append(self._sk_put("navigation/destination/commonName", dest))
        if eta:
            results.append(self._sk_put("navigation/destination/eta", eta))
        if last_wp:
            pos = {"latitude": last_wp["lat"], "longitude": last_wp["lon"]}
            results.append(self._sk_put("navigation/destination/position", pos))

        self._sk_results = results
        ok = sum(1 for r in results if r.get("ok"))
        log.info("route_plan: SignalK writes %d/%d ok (dest=%s, eta=%s)", ok, len(results), dest, eta)
        return results

    def _sk_put(self, path: str, value: Any) -> dict:
        import time
        try:
            self._publish_delta(path, value)
            last = None
            for _ in range(10):
                last = self._read_back(path)
                if last == value:
                    return {"path": path, "ok": True}
                time.sleep(0.2)
            err = "SignalK did not take the value (token missing or not approved for writing?)"
            log.warning("route_plan: SignalK write %s not confirmed: %s", path, err)
            return {"path": path, "ok": False, "error": err}
        except Exception as exc:
            log.warning("route_plan: SignalK write %s failed: %s", path, exc)
            return {"path": path, "ok": False, "error": str(exc)}

    def _publish_delta(self, path: str, value: Any) -> None:
        from datetime import datetime, timezone

        from websockets.sync.client import connect
        ws_url = (self.signalk_base.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
                  + "/signalk/v1/stream?subscribe=none")
        headers = {"Authorization": f"Bearer {self._sk_token}"} if self._sk_token else None
        stamp = datetime.fromtimestamp(self.wall(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        delta = {"context": "vessels.self",
                 "updates": [{"source": {"label": "boat-automation-route-plan"}, "timestamp": stamp,
                              "values": [{"path": path.replace("/", "."), "value": value}]}]}
        with connect(ws_url, additional_headers=headers, open_timeout=5, close_timeout=2) as ws:
            ws.send(json.dumps(delta))

    def _read_back(self, path: str) -> Any:
        url = f"{self.signalk_base}/signalk/v1/api/vessels/self/{path.replace('.', '/')}"
        headers = {"Accept": "application/json"}
        if self._sk_token:
            headers["Authorization"] = f"Bearer {self._sk_token}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return json.loads(resp.read()).get("value")
        except Exception:
            return None

    def _save(self) -> None:
        if not self.file or not self._plan:
            return
        p = Path(self.file)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._plan))
        tmp.replace(p)

    def restore(self) -> bool:
        if not self.file:
            return False
        p = Path(self.file)
        if not p.exists():
            return False
        try:
            self._plan = json.loads(p.read_text())
            return True
        except Exception:
            log.warning("route_plan: restore failed from %s", p)
            return False
