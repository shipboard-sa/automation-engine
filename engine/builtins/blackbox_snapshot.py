"""
Purpose: Capture state and a camera picture when something happens.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("engine.blackbox")

SOURCE = "boat-automation"


class BlackboxSnapshot:
    def __init__(self, cfg: dict | None, wall: Callable[[], float] = time.time,
                 post_fn: Callable[[str, str, dict], int] | None = None,
                 snap_fn: Callable[[str, str | None], bytes | None] | None = None):
        cfg = cfg or {}
        self.window_minutes: float = cfg.get("window_minutes", 10)
        self.camera_url: str | None = cfg.get("camera_url")
        self.camera_channel: int = cfg.get("camera_channel", 0)
        self.mxinv_url: str = cfg.get("mxinv_url", "http://localhost:8000")
        self.token_env: str = cfg.get("token_env", "MXINV_EVENTS_TOKEN")
        self.data_dir: str = cfg.get("data_dir", "data")
        self.camera_rules: set[str] = set(cfg.get("camera_rules") or [])
        self.dry_run: bool = cfg.get("dry_run", True)
        self.wall = wall
        self._post_fn = post_fn
        self._snap_fn = snap_fn

        self._trigger_time: float | None = None
        self._trigger_rule: str | None = None
        self._trigger_wall: float | None = None
        self._seen_p1: set[str] = set()
        self._pending = False
        self._cooldown_until: float = 0.0
        self.events: list[tuple[str, dict]] = []

    def tick(self, ann_active: dict[str, Any], engine: Any, now: float) -> None:
        wall = self.wall()

        if wall < self._cooldown_until:
            self._update_seen(ann_active)
            return

        if self._pending:
            elapsed = wall - (self._trigger_wall or wall)
            if elapsed >= self.window_minutes * 60:
                self._capture(engine, now)
                self._pending = False
                self._cooldown_until = wall + self.window_minutes * 60
            return

        new_p1 = self._check_new_p1(ann_active)
        if new_p1:
            self._trigger_time = now
            self._trigger_wall = wall
            self._trigger_rule = new_p1
            self._pending = True
            self.events.append((
                f"EMERGENCY alarm fired ({new_p1}) — blackbox snapshot armed, "
                f"capturing ±{self.window_minutes:.0f} min window",
                {"trigger_rule": new_p1, "window_minutes": self.window_minutes}
            ))

    def _check_new_p1(self, ann_active: dict[str, Any]) -> str | None:
        for key, alarm in ann_active.items():
            if getattr(alarm, "severity", None) == "EMERGENCY" and key not in self._seen_p1:
                self._seen_p1.add(key)
                return key
        current = set(ann_active)
        self._seen_p1 &= current
        return None

    def _update_seen(self, ann_active: dict[str, Any]) -> None:
        current = set(ann_active)
        self._seen_p1 &= current

    def _capture(self, engine: Any, now: float) -> None:
        wall = self.wall()
        trigger_wall = self._trigger_wall or wall

        signal_data = self._query_audit_window(engine, trigger_wall)
        want_camera = not self.camera_rules or self._trigger_rule in self.camera_rules
        camera_jpeg = self._grab_camera_snapshot() if want_camera else None
        config_state = self._capture_config(engine, now)

        body = {
            "source": SOURCE,
            "event_type": "blackbox",
            "trigger_rule": self._trigger_rule,
            "trigger_time": _iso(trigger_wall),
            "capture_time": _iso(wall),
            "window_minutes": self.window_minutes,
            "signal_data": signal_data,
            "config_snapshot": config_state,
        }
        if camera_jpeg is not None:
            body["camera_image_b64"] = base64.b64encode(camera_jpeg).decode("ascii")

        camera_status = "captured" if camera_jpeg else "skipped"
        n_signals = len(signal_data) if isinstance(signal_data, list) else 0
        self.events.append((
            f"blackbox snapshot captured for {self._trigger_rule}: "
            f"{n_signals} signal readings, camera {camera_status}",
            {"trigger_rule": self._trigger_rule, "signals": n_signals,
             "camera": camera_status}
        ))

        self._send_async("POST", "/api/logbook/events", body, "blackbox snapshot")

    def _query_audit_window(self, engine: Any, trigger_wall: float) -> list[dict]:
        table = getattr(engine, "table", None)
        if table is None:
            return []

        readings = []
        now = self._trigger_time or 0
        for name in sorted(table.names()):
            try:
                r = table.read(name, now)
            except Exception:
                continue
            readings.append({
                "signal": name,
                "value": _plain(r.value) if r.known else None,
                "known": r.known,
                "age_s": round(float(r.age), 3) if r.age is not None else None,
            })
        return readings

    def _grab_camera_snapshot(self) -> bytes | None:
        if not self.camera_url:
            log.info("blackbox: camera_url is null — skipping snapshot")
            return None
        if self._snap_fn:
            try:
                return self._snap_fn(self.camera_url, str(self.camera_channel))
            except Exception as e:
                log.warning("blackbox: camera snapshot failed: %s", e)
                return None
        try:
            return _reolink_snap(self.camera_url, self.camera_channel)
        except Exception as e:
            log.warning("blackbox: camera snapshot failed: %s", e)
            return None

    def _capture_config(self, engine: Any, now: float) -> dict:
        config: dict[str, Any] = {}

        config["relay_states"] = dict(getattr(engine, "image", {}))

        mode = getattr(engine, "mode", None)
        config["engine_mode"] = getattr(mode, "current", None) if mode else None

        rules = getattr(engine, "rules", None)
        if rules:
            live_count = sum(1 for r in rules.rules.values() if r.mode == "live")
            dry_run_count = sum(1 for r in rules.rules.values() if r.mode == "dry_run")
            config["rules_live"] = live_count
            config["rules_dry_run"] = dry_run_count
            active_rules = {rid: r.state.value for rid, r in rules.rules.items()
                           if r.state is not None and r.state.value != "idle"}
            config["active_rules"] = active_rules

        data_dir = Path(self.data_dir)
        for fname in ("engine.yml", "signals.yml", "rules.yml", "io_master.yml"):
            p = data_dir / fname
            try:
                data = p.read_bytes()
                config[f"{fname}_sha256"] = hashlib.sha256(data).hexdigest()
            except OSError:
                config[f"{fname}_sha256"] = "unreadable"

        return config

    def _post(self, method: str, path: str, body: dict) -> int:
        if self._post_fn:
            return self._post_fn(method, path, body)
        import os
        token = os.environ.get(self.token_env)
        url = self.mxinv_url.rstrip("/") + path
        data = json.dumps(body, default=str).encode()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def _send_async(self, method: str, path: str, body: dict, label: str) -> None:
        if self.dry_run:
            log.info("blackbox DRY RUN %s %s: trigger=%s, signals=%d",
                     method, path, body.get("trigger_rule"), len(body.get("signal_data", [])))
            return

        def _do():
            try:
                status = self._post(method, path, body)
                if 200 <= status < 300:
                    log.info("blackbox %s -> %d", label, status)
                else:
                    log.warning("blackbox %s -> %d", label, status)
            except OSError as e:
                log.warning("blackbox %s failed: %s", label, e)

        if self._post_fn:
            _do()
        else:
            threading.Thread(target=_do, daemon=True).start()

    def drain(self) -> list[tuple[str, dict]]:
        ev, self.events = self.events, []
        return ev


def _reolink_snap(hub_url: str, channel: int = 0) -> bytes:
    url = f"{hub_url}/cgi-bin/api.cgi?cmd=Snap&channel={channel}"
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, method="GET",
                                 headers={"User-Agent": "boat-automation-engine/blackbox"})
    with urllib.request.urlopen(req, timeout=10.0, context=ctx) as r:
        return r.read()


def _iso(wall: float | None) -> str | None:
    if wall is None:
        return None
    return datetime.fromtimestamp(wall, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plain(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_plain(x) for x in v]
    return str(v)
