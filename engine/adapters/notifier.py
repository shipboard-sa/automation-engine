"""
Purpose: Phone alerts through Pushover: emergency receipts, retries, acknowledgement, who gets what.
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
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from ..core import Event

log = logging.getLogger("engine.callhome")
RANK = {"EMERGENCY": 3, "ALARM": 2, "NOTICE": 1, "LOG": 0}
PRIORITY = {"EMERGENCY": 2, "ALARM": 2, "NOTICE": 0}
API = "https://api.pushover.net/1/"
USER_AGENT = "boat-automation/notifier"


@dataclass
class Recipient:
    name: str
    key: str
    min_severity: str = "ALARM"

    def wants(self, severity: str) -> bool:
        if self.min_severity == "none":
            return False
        return RANK.get(severity, 0) >= RANK[self.min_severity] and severity in PRIORITY


class PushoverApi(Protocol):
    def send(self, fields: dict, attachment: bytes | None = None) -> dict: ...
    def receipt(self, receipt: str) -> dict: ...
    def cancel(self, receipt: str) -> dict: ...


def _multipart(fields: dict, attachment: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"attachment\"; filename=\"camera.jpg\"\r\n"
                 f"Content-Type: image/jpeg\r\n\r\n".encode() + attachment)
    parts.append(f"--{boundary}--\r\n".encode())
    return b"\r\n".join(parts), f"multipart/form-data; boundary={boundary}"


class HttpPushover:

    def __init__(self, token: str, timeout: float = 15.0):
        self.token, self.timeout = token, timeout
        try:
            import certifi
            self.ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            self.ctx = ssl.create_default_context()

    def _call(self, path: str, data: dict | None = None, attachment: bytes | None = None) -> dict:
        if data is None:
            req = urllib.request.Request(API + path + "?" + urllib.parse.urlencode({"token": self.token}),
                                         headers={"User-Agent": USER_AGENT})
        elif attachment is not None:
            body_bytes, content_type = _multipart({"token": self.token, **data}, attachment)
            req = urllib.request.Request(API + path, data=body_bytes,
                                         headers={"User-Agent": USER_AGENT, "Content-Type": content_type})
        else:
            req = urllib.request.Request(API + path, data=urllib.parse.urlencode({"token": self.token, **data}).encode(),
                                         headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                body = json.load(e)
            except ValueError:
                body = {}
            return {"status": 0, "http": e.code, **body}

    def send(self, fields: dict, attachment: bytes | None = None) -> dict:
        return self._call("messages.json", fields, attachment=attachment)

    def validate(self, user_key: str) -> dict:
        return self._call("users/validate.json", {"user": user_key})

    def receipt(self, receipt: str) -> dict:
        return self._call(f"receipts/{receipt}.json")

    def cancel(self, receipt: str) -> dict:
        return self._call(f"receipts/{receipt}/cancel.json", {})


@dataclass
class _Job:
    kind: str
    fields: dict = field(default_factory=dict)
    rule: str = ""
    severity: str = ""
    receipt: str = ""
    attempts: int = 0
    next_try: float = 0.0
    names: list[str] = field(default_factory=list)
    resend_count: int = 0
    image: bytes | None = None
    queued_at: float | None = None
    sms_next: float = 0.0
    sms_held: bool = False


@dataclass
class _Open:
    rule: str
    receipt: str
    names: list[str]
    severity: str = "EMERGENCY"
    next_poll: float = 0.0
    resend_count: int = 0


def load_env_file(path: str | Path | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path:
        return out
    p = Path(os.path.expandvars(os.path.expanduser(str(path))))
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def from_config(cc: dict) -> tuple[str, list[Recipient]]:
    env = {**load_env_file(cc.get("secrets_file")), **os.environ}
    token = env.get(cc.get("token_env", "PUSHOVER_APP_TOKEN"), "")
    people = []
    for r in cc.get("recipients") or []:
        key = env.get(r["key_env"], "")
        if not key:
            log.warning("call-home: no key for %s (%s) - skipped", r["name"], r["key_env"])
            continue
        people.append(Recipient(r["name"], key, r.get("min_severity", "ALARM")))
    return token, people


class CallHome:
    def __init__(self, recipients: list[Recipient], api: PushoverApi, engine: Any, *,
                 retry: int = 60, expire: int = 3600, poll: float = 10.0, sound: str = "siren",
                 sounds: dict[str, str] | None = None,
                 alarm_retry: int = 300, alarm_expire: int = 7200,
                 title: str = "Boat", notify_clear: bool = True,
                 backoff: tuple[float, float] = (5.0, 120.0), clock: Callable[[], float] = time.monotonic,
                 snap_fn: Callable[[str, str], bytes | None] | None = None,
                 camera_rules: set[str] | None = None,
                 ok_file: str | None = None, check_every: float = 6 * 3600.0):
        self.ok_file, self.check_every = ok_file, check_every
        self.next_check = 0.0
        self.people, self.api, self.engine = recipients, api, engine
        self.snap_fn = snap_fn
        self.camera_rules: set[str] = camera_rules or set()
        self.by_key = {p.key: p.name for p in recipients}
        self.retry, self.expire, self.poll, self.sound = max(30, retry), min(10800, expire), max(5.0, poll), sound
        self.alarm_retry, self.alarm_expire = max(30, alarm_retry), min(10800, alarm_expire)
        self.title, self.notify_clear, self.clock = title, notify_clear, clock
        self.sounds = {"EMERGENCY": sound, **(sounds or {})}
        self.backoff_min, self.backoff_max = backoff
        self.jobs: deque[_Job] = deque()
        self.open: dict[str, _Open] = {}
        self.sent_to: dict[str, list[str]] = {}
        self.stats = {"sent": 0, "failed": 0, "skipped_sim": 0, "acked": 0, "expired": 0, "resent": 0,
                      "cancelled": 0, "dropped_cleared": 0}
        self.delivered: set[str] = set()
        self._inflight: _Job | None = None
        self.audit: Callable[..., None] | None = None
        self.sms_fallback: dict[str, Any] = {"enabled": False, "dry_run": True, "after_s": 600.0,
                                             "max_per_hour": 6, "retry_s": 300.0}
        self.fail_since: float | None = None
        self.sms_fallback_rules: set[str] = set()
        self.sms_fallback_times: deque[float] = deque()
        self.sms: Any = None
        self.aboard: Callable[[str], bool] | None = None
        self.buzzer_ok: Callable[[], bool] = lambda: False
        self.backup_after = 300.0
        self.backup: dict[str, tuple[float, _Job]] = {}
        self.held: dict[str, dict[str, str]] = {}

    def _audit(self, rule: str, ref: str, names: list[str], status: str, detail: dict | None = None) -> None:
        if self.audit is None:
            return
        for n in names or ["?"]:
            try:
                self.audit(rule, ref, n, status, detail)
            except Exception:
                log.exception("call-home audit row failed")

    def on_event(self, ev: Event) -> None:
        if ev.kind == "alarm" and ev.severity in PRIORITY:
            if ev.data.get("quiet"):
                return
            if ev.simulated:
                self.stats["skipped_sim"] += 1
                return
            named = ev.data.get("notify") or []
            who = ([p for p in self.people if p.name in named] if named
                   else [p for p in self.people if p.wants(ev.severity)])
            if not who:
                return
            if ev.source in self.open:
                self._cancel(ev.source)
            msg = ev.data.get("message") or ev.what
            fields = {"user": ",".join(p.key for p in who), "title": f"{ev.severity} {ev.source} - {self.title}",
                      "message": msg, "priority": PRIORITY[ev.severity]}
            if self.sounds.get(ev.severity):
                fields["sound"] = self.sounds[ev.severity]
            if ev.severity == "EMERGENCY":
                fields.update(retry=self.retry, expire=self.expire, tags=ev.source)
            elif ev.severity == "ALARM":
                fields.update(retry=self.alarm_retry, expire=self.alarm_expire, tags=ev.source)
            on_board = []
            if self.aboard is not None and (ev.severity == "NOTICE" or self.buzzer_ok()):
                on_board = [p for p in who if self.aboard(p.name)]
            away = [p for p in who if p not in on_board]
            if on_board:
                names = [p.name for p in on_board]
                if ev.severity == "EMERGENCY":
                    later = dict(fields, user=",".join(p.key for p in on_board))
                    due = self.backup.get(ev.source, (self.clock() + self.backup_after,))[0]
                    self.backup[ev.source] = (due, _Job("send", later, ev.source, ev.severity, names=names))
                else:
                    for n in names:
                        self.held.setdefault(n, {})[ev.source] = msg
                    self._told(ev.source, ev.severity)
                self._audit(ev.source, "alarm", names, "cancelled", {"why": "aboard: buzzer / screens"})
            if not away:
                return
            fields["user"] = ",".join(p.key for p in away)
            self.sent_to[ev.source] = [p.name for p in away]
            self.jobs.append(_Job("send", fields, ev.source, ev.severity, names=[p.name for p in away]))
            self._audit(ev.source, "alarm", [p.name for p in away], "queued", {"severity": ev.severity})
        elif ev.kind == "clear":
            for items in self.held.values():
                items.pop(ev.source, None)
            if ev.source in self.backup and not ev.simulated:
                self._quiet_backup(ev.source)
            was_out = ev.source in self.delivered or bool(self._inflight and self._inflight.rule == ev.source)
            dropped = self._drop_unsent(ev.source)
            self.delivered.discard(ev.source)
            self.sms_fallback_rules.discard(ev.source)
            if ev.severity in ("EMERGENCY", "ALARM"):
                self._cancel(ev.source)
            names = self.sent_to.pop(ev.source, [])
            if not self.notify_clear or ev.simulated:
                return
            if dropped and not was_out:
                j = dropped[-1]
                self._audit(ev.source, "clear", j.names, "queued", {"after_the_fact": True})
                self.jobs.append(_Job("send", {"user": j.fields["user"],
                                               "title": f"CLEARED {ev.source} - {self.title}",
                                               "message": f"Raised and cleared while the boat could not reach the phones "
                                                          f"(not sent at the time): {j.fields.get('message', '')}",
                                               "priority": 0}, ev.source, "clear", names=list(j.names)))
            elif ev.severity in ("EMERGENCY", "ALARM") and names:
                keys = [p.key for p in self.people if p.name in names]
                self.jobs.append(_Job("send", {"user": ",".join(keys), "title": f"CLEARED {ev.source} - {self.title}",
                                               "message": ev.what, "priority": 0}, ev.source, "clear", names=list(names)))
                self._audit(ev.source, "clear", names, "queued")
        elif ev.kind == "ack" and str(ev.data.get("by", "")).startswith("pushover:"):
            self.backup.clear()
        elif ev.kind == "ack" and not str(ev.data.get("by", "")).startswith("pushover:"):
            self.backup.clear()
            for rule in list(self.open):
                self._cancel(rule)

    def _quiet_backup(self, rule: str) -> None:
        due, job = self.backup[rule]
        if job.severity == "clear":
            return
        if not self.notify_clear:
            del self.backup[rule]
            return
        self.backup[rule] = (due, _Job("send", {
            "user": job.fields["user"], "title": f"CLEARED {rule} - {self.title}",
            "message": f"Raised and cleared with nobody acknowledging: {job.fields.get('message', '')}",
            "priority": -1}, rule, "clear", names=list(job.names)))

    def _drop_unsent(self, rule: str) -> list[_Job]:
        dropped = [j for j in self.jobs if j.kind == "send" and j.rule == rule and j.severity != "clear"
                   and j is not self._inflight]
        if dropped:
            self.jobs = deque(j for j in self.jobs if not any(j is d for d in dropped))
            self.stats["dropped_cleared"] += len(dropped)
            for j in dropped:
                self._audit(rule, "alarm", j.names, "cancelled", {"why": "cleared before it could be sent"})
            self._note(f"{rule} cleared before it could be sent - {len(dropped)} queued message(s) replaced by "
                       f"one after-the-fact note", self.clock())
        return dropped

    def _cancel(self, rule: str) -> None:
        o = self.open.pop(rule, None)
        if o:
            self.jobs.append(_Job("cancel", rule=rule, receipt=o.receipt, names=list(o.names)))
        else:
            self.jobs = deque(j for j in self.jobs if not (j.kind == "send" and j.rule == rule
                                                            and j.severity in ("EMERGENCY", "ALARM")
                                                            and j is not self._inflight))

    def _mark_ok(self) -> None:
        if not self.ok_file:
            return
        try:
            Path(self.ok_file).write_text(f"{time.time():.0f}", encoding="utf-8")
        except OSError as e:
            log.warning("call-home: %s not written (%s)", self.ok_file, e)

    async def check_path(self) -> None:
        now = self.clock()
        if not self.ok_file or not self.people or now < self.next_check:
            return
        self.next_check = now + self.check_every
        for p in self.people:
            try:
                res = await asyncio.to_thread(self.api.validate, p.key)
            except OSError as e:
                res = {"status": 0, "offline": str(e)}
            if res.get("status") != 1:
                log.warning("call-home: path check failed for %s (%s)", p.name, res.get("errors") or res)
                self.next_check = now + min(self.check_every, 900.0)
                return
        self._mark_ok()

    async def step(self) -> None:
        now = self.clock()
        self._due_backups(now)
        self._summaries()
        for j in self.jobs:
            if j.queued_at is None:
                j.queued_at = now
        while self.jobs and self.jobs[0].next_try <= now:
            job = self.jobs[0]
            call = self.api.send if job.kind == "send" else self.api.cancel
            arg = job.fields if job.kind == "send" else job.receipt
            if (job.kind == "send" and job.severity in ("EMERGENCY", "ALARM") and job.image is None
                    and self.snap_fn and (not self.camera_rules or job.rule in self.camera_rules)):
                try:
                    job.image = await asyncio.to_thread(self.snap_fn, job.rule, job.fields.get("message", ""))
                except Exception:
                    pass
            self._inflight = job
            try:
                if job.kind == "send":
                    res = await asyncio.to_thread(call, arg, attachment=job.image)
                else:
                    res = await asyncio.to_thread(call, arg)
            except OSError as e:
                res = {"status": 0, "offline": str(e)}
            finally:
                self._inflight = None
            if res.get("status") == 1:
                self._remove(job)
                self.fail_since = None
                self._done(job, res, now)
                continue
            if "offline" in res or res.get("http", 500) >= 500 or res.get("http") == 429:
                if self.fail_since is None:
                    self.fail_since = now
                job.attempts += 1
                job.next_try = now + min(self.backoff_max, self.backoff_min * 2 ** (job.attempts - 1))
                if job.attempts in (1, 5):
                    log.warning("call-home %s %s failed (%s) - retry", job.kind, job.rule, res)
                    if job.kind == "send":
                        self._audit(job.rule, "clear" if job.severity == "clear" else "alarm", job.names, "failed",
                                    {"attempt": job.attempts, "retrying": True,
                                     "error": "offline" if "offline" in res else f"http {res.get('http')}"})
                break
            self._remove(job)
            self.stats["failed"] += 1
            self._audit(job.rule, "clear" if job.severity == "clear" else "alarm", job.names, "failed",
                        {"kind": job.kind, "retrying": False, "error": str(res.get("errors") or res.get("http") or "rejected")})
            self._note(f"{job.kind} {job.rule} REJECTED by Pushover: {res.get('errors') or res}", now, "ALARM")
        if not self.jobs:
            self.fail_since = None
        await self._sms_fallback(now)
        for o in list(self.open.values()):
            if o.next_poll > now:
                continue
            o.next_poll = now + self.poll
            try:
                r = await asyncio.to_thread(self.api.receipt, o.receipt)
            except OSError:
                continue
            if r.get("acknowledged"):
                who = self.by_key.get(r.get("acknowledged_by", ""), "?")
                self.open.pop(o.rule, None)
                self.stats["acked"] += 1
                self._audit(o.rule, "alarm", [who], "acked", {"device": r.get("acknowledged_by_device") or None})
                self._note(f"{o.rule} acked on phone by {who} ({r.get('acknowledged_by_device') or '?'})", now)
                for rule in list(self.open):
                    self._cancel(rule)
                self.engine.ack(now, by=f"pushover:{who}")
            elif r.get("expired"):
                cycle = o.resend_count + 1
                sev = o.severity
                self.open.pop(o.rule, None)
                self.stats["expired"] += 1
                self._audit(o.rule, "alarm", o.names, "expired", {"cycle": cycle, "severity": sev})
                if o.resend_count == 0 and sev == "EMERGENCY" and self.sms:
                    self._note(f"{o.rule} EMERGENCY NOT acked on any phone before expiry - escalating to SMS", now, "EMERGENCY")
                    try:
                        self.sms.send_escalation(o.rule, "EMERGENCY", f"UNACKED: {o.rule} expired on Pushover", o.names)
                    except Exception:
                        log.exception("sms escalation failed for %s", o.rule)
                retry = self.retry if sev == "EMERGENCY" else self.alarm_retry
                expire = self.expire if sev == "EMERGENCY" else self.alarm_expire
                names = self.sent_to.get(o.rule)
                if names:
                    keys = [p.key for p in self.people if p.name in names]
                    if keys:
                        msg = f"STILL UNACKED: {o.rule} - cycle {cycle + 1}"
                        fields = {"user": ",".join(keys),
                                  "title": f"{sev} {o.rule} - {self.title}",
                                  "message": msg, "priority": 2,
                                  "retry": retry, "expire": expire, "tags": o.rule}
                        if self.sounds.get(sev):
                            fields["sound"] = self.sounds[sev]
                        self.jobs.append(_Job("send", fields, o.rule, sev, names=list(names),
                                             resend_count=cycle))
                        self.stats["resent"] += 1
                        self._audit(o.rule, "alarm", names, "resent", {"cycle": cycle + 1})
                        self._note(f"{o.rule} {sev} expired - re-sending (cycle {cycle + 1})", now, sev)

    async def _sms_fallback(self, now: float) -> None:
        cfg = self.sms_fallback
        if not cfg.get("enabled") or self.fail_since is None:
            return
        for job in list(self.jobs):
            if (job.kind != "send" or job.severity != "EMERGENCY" or job.resend_count or job.rule in self.sms_fallback_rules
                    or job.queued_at is None or now - job.queued_at < cfg["after_s"] or now < job.sms_next):
                continue
            while self.sms_fallback_times and now - self.sms_fallback_times[0] >= 3600.0:
                self.sms_fallback_times.popleft()
            if len(self.sms_fallback_times) >= int(cfg["max_per_hour"]):
                if not job.sms_held:
                    job.sms_held = True
                    self._audit(job.rule, "alarm", job.names, "sms_fallback_held", {"why": "hourly SMS bound reached"})
                    self._note(f"{job.rule} SMS fallback held: {cfg['max_per_hour']} an hour already used", now, "ALARM")
                continue
            job.sms_held = False
            mins = int((now - job.queued_at) // 60)
            what = f"{job.rule} EMERGENCY - SMS FALLBACK, phone push undelivered {mins} min: {job.fields.get('message', '')}"
            self.sms_fallback_times.append(now)
            if cfg.get("dry_run", True):
                self.sms_fallback_rules.add(job.rule)
                self._audit(job.rule, "alarm", job.names, "sms_fallback_dry_run", {"undelivered_min": mins})
                self._note(f"{job.rule} SMS FALLBACK DRY RUN (would SMS {', '.join(job.names)}): {what}", now, "EMERGENCY")
                continue
            if not self.sms:
                job.sms_next = now + cfg["retry_s"]
                self._audit(job.rule, "alarm", job.names, "sms_fallback_failed", {"error": "no sms connector"})
                self._note(f"{job.rule} SMS fallback NOT sent: no SMS connector configured", now, "ALARM")
                continue
            before = dict(getattr(self.sms, "stats", {}) or {})
            try:
                await asyncio.to_thread(self.sms.send_escalation, job.rule, "EMERGENCY", what, job.names)
            except Exception:
                log.exception("sms fallback failed for %s", job.rule)
            after = dict(getattr(self.sms, "stats", {}) or {})
            if after and (after.get("sent", 0) > before.get("sent", 0) or after.get("dry_run", 0) > before.get("dry_run", 0)):
                self.sms_fallback_rules.add(job.rule)
                self._audit(job.rule, "alarm", job.names, "sms_fallback_sent", {"undelivered_min": mins})
                self._note(f"{job.rule} EMERGENCY undelivered by Pushover {mins} min - SMS fallback sent to {', '.join(job.names)}",
                           now, "EMERGENCY")
            elif not after:
                self.sms_fallback_rules.add(job.rule)
                self._audit(job.rule, "alarm", job.names, "sms_fallback_sent", {"undelivered_min": mins})
            else:
                job.sms_next = now + cfg["retry_s"]
                self._audit(job.rule, "alarm", job.names, "sms_fallback_failed", {"error": "connector send failed"})
                self._note(f"{job.rule} SMS fallback FAILED (SMS connector / router unreachable) - retry in {int(cfg['retry_s'])} s",
                           now, "ALARM")

    def _remove(self, job: _Job) -> None:
        if self.jobs and self.jobs[0] is job:
            self.jobs.popleft()
        else:
            self.jobs = deque(j for j in self.jobs if j is not job)

    def _done(self, job: _Job, res: dict, now: float) -> None:
        if job.kind == "cancel":
            self.stats["cancelled"] += 1
            self._audit(job.rule, "alarm", job.names, "cancelled", {"why": "phone repeats cancelled"})
            self._note(f"{job.rule} phone repeats cancelled", now)
            return
        self.stats["sent"] += 1
        self._mark_ok()
        if job.severity != "clear":
            self.delivered.add(job.rule)
            self._told(job.rule, job.severity)
        names = self.sent_to.get(job.rule, []) if job.severity != "clear" else []
        self._audit(job.rule, "clear" if job.severity == "clear" else "alarm", job.names, "sent",
                    {"emergency": True} if res.get("receipt") else None)
        self._note(f"sent {job.severity} {job.rule} to {', '.join(names) or 'recipients'}", now)
        if res.get("receipt"):
            self.open[job.rule] = _Open(job.rule, res["receipt"], names, severity=job.severity,
                                        next_poll=now + self.poll, resend_count=job.resend_count)

    def _told(self, rule: str, severity: str) -> None:
        rules = getattr(self.engine, "rules", None)
        if rules is not None:
            rules.mark_told(rule, severity)

    def _due_backups(self, now: float) -> None:
        if not self.backup:
            return
        dead = not self.buzzer_ok()
        for rule, (due, job) in list(self.backup.items()):
            if job.severity == "clear":
                if now >= due:
                    del self.backup[rule]
                    self.jobs.append(job)
                    self._audit(rule, "clear", job.names, "queued", {"after_the_fact": True})
                continue
            if dead or now >= due:
                del self.backup[rule]
                why = "the buzzer is not working" if dead else "not acknowledged aboard"
                job.fields["message"] = f"{job.fields.get('message', '')} ({why})"
                self.sent_to[rule] = sorted({*self.sent_to.get(rule, []), *job.names})
                self.jobs.append(job)
                self._audit(rule, "alarm", job.names, "queued", {"why": why})

    def _summaries(self) -> None:
        if self.aboard is None:
            return
        for p in self.people:
            items = self.held.get(p.name)
            if items and not self.aboard(p.name):
                del self.held[p.name]
                text = "Still open on the boat:\n" + "\n".join(f"- {m}" for m in items.values())
                self.jobs.append(_Job("send", {"user": p.key, "title": f"SUMMARY - {self.title}",
                                               "message": text[:1000], "priority": 0}, "summary", "clear", names=[p.name]))

    def _note(self, what: str, now: float, severity: str | None = None) -> None:
        note = getattr(self.engine, "note", None)
        if note:
            note("callhome", what, now, severity=severity)
        log.info("call-home: %s", what)

    async def run(self, stop: asyncio.Event, period: float = 1.0) -> None:
        while not stop.is_set():
            try:
                await self.check_path()
                await self.step()
            except Exception:
                log.exception("call-home step failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=period)
            except asyncio.TimeoutError:
                pass
