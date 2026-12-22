"""
Purpose: Loudspeaker deck alarm.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json as _json
import logging
import os
import ssl
import subprocess
import threading
import urllib.request
from enum import Enum, auto
from typing import TYPE_CHECKING
from urllib.parse import urlencode

if TYPE_CHECKING:
    from ..arbiter import Arbiter

log = logging.getLogger(__name__)

NAME = "deck_alarm"


class Stage(Enum):
    IDLE = auto()
    BUZZING = auto()
    POWERING_UP = auto()
    CONFIGURING = auto()
    PLAYING = auto()
    HORNING = auto()
    RESTORING = auto()
    POWERING_DOWN = auto()


class DeckAlarm:
    def __init__(self, cfg: dict | None):
        cfg = cfg or {}
        self.stereo_output: str = cfg.get("stereo_output", "fusion_stereo_power")
        self.horn_output: str = cfg.get("horn_output", "train_horn")
        self.horn_buzz_output: str = cfg.get("horn_buzz_output", "horns")
        self.deck_lights_output: str = cfg.get("deck_lights_output", "deck_lights")
        self.mp3_path: str = cfg.get("mp3_path", "audio/deterrent.mp3")
        self.playback_url: str | None = cfg.get("playback_url")
        self.boot_delay: float = cfg.get("boot_delay_s", 8.0)
        self.play_timeout: float = cfg.get("play_timeout_s", 30.0)
        self.horn_duration: float = cfg.get("horn_duration_s", 3.0)
        self.horn_buzz_duration: float = cfg.get("horn_buzz_duration_s", 2.0)
        self.loud_volume: int = cfg.get("loud_volume", 20)
        self.normal_volume: int = cfg.get("normal_volume", 10)
        self.signalk_base: str = cfg.get("signalk_url", "http://127.0.0.1:3000").rstrip("/")
        self.strike_decay: float = cfg.get("strike_decay_s", 120.0)
        token_env = cfg.get("token_env", "SIGNALK_TOKEN")
        self._sk_token: str | None = os.environ.get(token_env) if token_env else None

        self._messages: dict[int, str] = {}
        for k, v in (cfg.get("messages") or {}).items():
            self._messages[int(k)] = str(v)

        cam = cfg.get("camera") or {}
        self._cam_hub: str = str(cam.get("hub", "")).rstrip("/")
        env = os.environ
        self._cam_user: str = env.get(cam.get("user_env", "REOLINK_USER"), "")
        self._cam_password: str = env.get(cam.get("password_env", "REOLINK_PASSWORD"), "")
        self._cam_channels: list[int] = cam.get("channels", [0, 1])
        self._cam_brightness: int = cam.get("brightness", 100)
        self._cam_token: str | None = None

        self._triggers: dict[str, bool] = {}
        for t in cfg.get("triggers") or []:
            self._triggers[t["rule"]] = bool(t.get("horn", False))

        self.stage = Stage.IDLE
        self._stage_entered: float = 0.0
        self._strikes: int = 0
        self._level: int = 0
        self._last_strike_time: float = 0.0
        self._player: subprocess.Popen | None = None
        self._remote_playing = False
        self._horns_held: set[str] = set()

    def outputs(self) -> dict[str, str]:
        return {
            self.stereo_output: NAME,
            self.horn_output: NAME,
            self.horn_buzz_output: NAME,
            self.deck_lights_output: NAME,
        }

    def on_alarm(self, rule_id: str) -> bool:
        if rule_id not in self._triggers:
            return False
        self._strikes += 1
        self._level = min(self._strikes, 3)
        self._last_strike_time = 0.0
        log.info("deck_alarm: STRIKE %d (level %d) from %s", self._strikes, self._level, rule_id)
        if self.stage != Stage.IDLE:
            log.info("deck_alarm: sequence already running (stage=%s), strike recorded for next cycle", self.stage.name)
            return True
        self._start_level()
        return True

    def on_clear(self, rule_id: str) -> bool:
        if rule_id not in self._triggers:
            return False
        log.info("deck_alarm: camera cleared (%s) — sequence continues (strike %d, level %d)",
                 rule_id, self._strikes, self._level)
        return True

    def fire(self, horn: bool = False) -> None:
        if self.stage != Stage.IDLE:
            log.info("deck_alarm: already active (stage=%s), ignoring fire()", self.stage.name)
            return
        self._strikes = 2 if not horn else 3
        self._level = min(self._strikes, 3)
        self._last_strike_time = 0.0
        self._start_level()

    def stop(self) -> None:
        if self.stage == Stage.IDLE and self._strikes == 0:
            return
        log.info("deck_alarm: STOP/disarm requested (was %s, strikes=%d)", self.stage.name, self._strikes)
        self._kill_player()
        self._strikes = 0
        self._level = 0
        self._last_strike_time = 0.0
        if self.stage != Stage.IDLE:
            self.stage = Stage.RESTORING
            self._stage_entered = 0.0

    def _start_level(self) -> None:
        if self._level == 1:
            self.stage = Stage.BUZZING
        else:
            self.stage = Stage.POWERING_UP
        self._stage_entered = 0.0
        threading.Thread(target=self._spotlight, args=(True,), daemon=True).start()
        log.info("deck_alarm: FIRE level %d (strikes=%d)", self._level, self._strikes)

    def tick(self, arbiter: Arbiter, now: float) -> tuple[list[str], dict[str, bool]]:
        if self._last_strike_time == 0.0 and self._strikes > 0:
            self._last_strike_time = now

        if self.stage == Stage.IDLE and self._strikes > 0:
            if now - self._last_strike_time >= self.strike_decay:
                log.info("deck_alarm: strike counter reset (decay %.0fs, no new detections)", self.strike_decay)
                self._strikes = 0
                self._level = 0
                self._last_strike_time = 0.0
            return [], {}

        if self.stage == Stage.IDLE:
            return [], {}

        if self._stage_entered == 0.0:
            self._stage_entered = now

        elapsed = now - self._stage_entered
        events: list[str] = []
        writes: dict[str, bool] = {}

        if self.stage == Stage.BUZZING:
            self._horn(arbiter, self.horn_buzz_output, True, now, writes)
            if elapsed >= self.horn_buzz_duration:
                self._horn(arbiter, self.horn_buzz_output, False, now, writes)
                events.append("deck_alarm: level 1 complete (buzz + spotlight)")
                self.stage = Stage.POWERING_DOWN
                self._stage_entered = now

        elif self.stage == Stage.POWERING_UP:
            if arbiter.builtin_set(NAME, self.stereo_output, True, now):
                writes[self.stereo_output] = True
            if self._level >= 3:
                if arbiter.builtin_set(NAME, self.deck_lights_output, True, now):
                    writes[self.deck_lights_output] = True
            if elapsed >= self.boot_delay:
                self.stage = Stage.CONFIGURING
                self._stage_entered = now
                events.append("deck_alarm: Fusion boot complete, configuring")

        elif self.stage == Stage.CONFIGURING:
            self._sk_put("entertainment/device/fusion1/output/zone1/source", "source2")
            self._sk_put("entertainment/device/fusion1/output/zone2/source", "source2")
            self._sk_put("entertainment/device/fusion1/output/zone1/volume/master", 0)
            self._sk_put("entertainment/device/fusion1/output/zone2/volume/master", self.loud_volume)
            log.info("deck_alarm: N2K configured (AUX, Z1=0, Z2=%d)", self.loud_volume)
            self.stage = Stage.PLAYING
            self._stage_entered = now
            msg_file = self._messages.get(self._level)
            events.append("deck_alarm: playing level %d message (%s)" % (self._level, msg_file or "default"))
            self._start_player(msg_file)

        elif self.stage == Stage.PLAYING:
            done = self._player_done() or elapsed >= self.play_timeout
            if done:
                self._kill_player()
                if self._level >= 3:
                    self.stage = Stage.HORNING
                    self._stage_entered = now
                    self._horn(arbiter, self.horn_output, True, now, writes)
                    events.append("deck_alarm: level 3 — sounding train horn")
                else:
                    self.stage = Stage.RESTORING
                    self._stage_entered = now

        elif self.stage == Stage.HORNING:
            if elapsed >= self.horn_duration:
                self._horn(arbiter, self.horn_output, False, now, writes)
                self.stage = Stage.RESTORING
                self._stage_entered = now

        elif self.stage == Stage.RESTORING:
            if elapsed >= 1.0:
                self._sk_put("entertainment/device/fusion1/output/zone1/volume/master", self.normal_volume)
                self._sk_put("entertainment/device/fusion1/output/zone2/volume/master", self.normal_volume)
                self._sk_put("entertainment/device/fusion1/output/zone1/source", "source6")
                self._sk_put("entertainment/device/fusion1/output/zone2/source", "source6")
                log.info("deck_alarm: N2K restored (BT, vol %d)", self.normal_volume)
                self.stage = Stage.POWERING_DOWN
                self._stage_entered = now
                events.append("deck_alarm: restoring Fusion config")

        elif self.stage == Stage.POWERING_DOWN:
            for horn in sorted(self._horns_held):
                self._horn(arbiter, horn, False, now, writes)
            if arbiter.builtin_set(NAME, self.stereo_output, False, now):
                writes[self.stereo_output] = False
            if arbiter.builtin_set(NAME, self.deck_lights_output, False, now):
                writes[self.deck_lights_output] = False
            threading.Thread(target=self._spotlight, args=(False,), daemon=True).start()
            self.stage = Stage.IDLE
            self._stage_entered = 0.0
            events.append("deck_alarm: sequence complete (level %d, strikes %d)" % (self._level, self._strikes))
            new_level = min(self._strikes, 3)
            if new_level > self._level:
                self._level = new_level
                log.info("deck_alarm: new strikes arrived during sequence, escalating to level %d", self._level)
                self._start_level()

        return events, writes

    def _horn(self, arbiter: Arbiter, output: str, on: bool, now: float, writes: dict[str, bool]) -> None:
        if on:
            self._horns_held.add(output)
        else:
            self._horns_held.discard(output)
        if arbiter.builtin_set(NAME, output, on, now):
            writes[output] = on


    def _sk_put(self, path: str, value) -> bool:
        url = f"{self.signalk_base}/signalk/v1/api/vessels/self/{path}"
        try:
            data = _json.dumps({"value": value}).encode()
            headers = {"Content-Type": "application/json"}
            if self._sk_token:
                headers["Authorization"] = f"Bearer {self._sk_token}"
            req = urllib.request.Request(url, data=data, method="PUT", headers=headers)
            urllib.request.urlopen(req, timeout=5)
            return True
        except Exception:
            log.exception("deck_alarm: SignalK PUT failed: %s = %r", path, value)
            return False


    def _cam_post(self, cmds: list) -> list | None:
        if not self._cam_hub:
            return None
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        q = f"cmd={cmds[0]['cmd']}"
        if self._cam_token:
            q += f"&token={self._cam_token}"
        url = f"{self._cam_hub}/api.cgi?{q}"
        try:
            data = _json.dumps(cmds).encode()
            req = urllib.request.Request(url, data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5, context=ctx) as r:
                body = r.read()
                try:
                    return _json.loads(body.decode())
                except (UnicodeDecodeError, _json.JSONDecodeError):
                    return [{"code": 0}]
        except Exception:
            log.exception("deck_alarm: camera hub POST failed: %s", cmds[0].get("cmd"))
            return None

    def _cam_login(self) -> bool:
        if not (self._cam_hub and self._cam_user and self._cam_password):
            return False
        res = self._cam_post([{"cmd": "Login", "param": {"User": {
            "Version": "0", "userName": self._cam_user, "password": self._cam_password}}}])
        if not res or res[0].get("code") != 0:
            log.warning("deck_alarm: camera hub login failed: %s", res)
            return False
        self._cam_token = res[0]["value"]["Token"]["name"]
        return True

    def _spotlight(self, on: bool) -> None:
        if not self._cam_hub:
            return
        if not self._cam_token:
            if not self._cam_login():
                return
        for ch in self._cam_channels:
            if on:
                self._cam_post([{"cmd": "Snap", "action": 0, "param": {"channel": ch}}])
            cmd = [{"cmd": "SetWhiteLed", "action": 1, "param": {"WhiteLed": {
                "channel": ch, "state": 1 if on else 0,
                "bright": self._cam_brightness if on else 0, "mode": 1}}}]
            res = self._cam_post(cmd)
            if res and any((r.get("error") or {}).get("rspCode") == -6 for r in res):
                self._cam_token = None
                if self._cam_login():
                    self._cam_post(cmd)
            state_str = "ON" if on else "OFF"
            log.info("deck_alarm: spotlight %s ch%d (bright=%d)", state_str, ch, self._cam_brightness if on else 0)


    def _start_player(self, message_file: str | None = None) -> None:
        if self.playback_url:
            self._start_remote_player(message_file)
        else:
            self._start_local_player(message_file)

    def _start_remote_player(self, message_file: str | None = None) -> None:
        try:
            url = self.playback_url
            if message_file:
                url += "?" + urlencode({"file": message_file})
            req = urllib.request.Request(url, method="POST")
            urllib.request.urlopen(req, timeout=5)
            self._remote_playing = True
            log.info("deck_alarm: triggered remote playback on the remote player (%s)", url)
        except Exception:
            log.exception("deck_alarm: failed to trigger remote playback at %s", self.playback_url)

    def _start_local_player(self, message_file: str | None = None) -> None:
        mp3 = self.mp3_path
        if message_file:
            mp3 = os.path.join(os.path.dirname(mp3), message_file)
        try:
            self._player = subprocess.Popen(
                ["mpv", "--no-video", "--really-quiet", mp3],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            try:
                self._player = subprocess.Popen(
                    ["aplay", mp3],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except FileNotFoundError:
                log.error("deck_alarm: no audio player found (mpv or aplay)")

    def _player_done(self) -> bool:
        if self._remote_playing:
            return False
        if self._player is None:
            return True
        return self._player.poll() is not None

    def _kill_player(self) -> None:
        self._remote_playing = False
        if self._player and self._player.poll() is None:
            self._player.terminate()
            self._player = None

    def active(self) -> bool:
        return self.stage != Stage.IDLE

    def view(self) -> dict:
        return {
            "stage": self.stage.name,
            "strikes": self._strikes,
            "level": self._level,
        }
