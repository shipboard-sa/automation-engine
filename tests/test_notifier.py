"""
Purpose: Pushover alerts: receipts, retries, acknowledgement, recipients.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: python -m pytest
"""
import asyncio
import copy
from pathlib import Path

from engine.adapters.notifier import CallHome, Recipient, from_config, load_env_file
from engine.config import load
from engine.core import Engine, Event

DATA = Path(__file__).resolve().parents[1] / "data"
OWNER, CREW = Recipient("Owner", "k-owner", "NOTICE"), Recipient("Crew", "k-crew", "ALARM")


class FakePushover:
    def __init__(self):
        self.sent, self.cancelled, self.polls = [], [], 0
        self.offline = False
        self.state: dict[str, dict] = {}
        self.n = 0

    def send(self, fields, attachment=None):
        if self.offline:
            raise OSError("no route")
        self.sent.append(fields)
        if fields.get("priority") == 2:
            self.n += 1
            r = f"r{self.n}"
            self.state[r] = {"status": 1, "acknowledged": 0, "expired": 0}
            return {"status": 1, "receipt": r}
        return {"status": 1}

    def receipt(self, r):
        self.polls += 1
        return self.state[r]

    def cancel(self, r):
        self.cancelled.append(r)
        return {"status": 1}


class FakeEngine:
    def __init__(self):
        self.acks, self.notes = [], []

    def ack(self, now, by=""):
        self.acks.append(by)
        return []

    def note(self, source, what, now, severity=None, data=None):
        self.notes.append((what, severity))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def ch(api=None, eng=None, clock=None, people=(OWNER, CREW)):
    return CallHome(list(people), api or FakePushover(), eng or FakeEngine(), clock=clock or Clock(), poll=10)


def alarm(sev, rule="WF-101", sim=False):
    return Event(1.0, rule, f"{sev} high water salon", sim, kind="alarm", severity=sev,
                 data={"message": "High water - salon bilge"})


def step(c):
    asyncio.run(c.step())


def test_p1_is_one_emergency_request_to_everyone_who_wants_it():
    c = ch()
    c.on_event(alarm("EMERGENCY"))
    step(c)
    (m,) = c.api.sent
    assert m["priority"] == 2 and m["user"] == "k-owner,k-crew"
    assert m["retry"] == 60 and m["sound"] == "siren" and m["message"] == "High water - salon bilge"
    assert "WF-101" in c.open


def test_p2_high_priority_and_nudge_only_to_who_opted_in():
    c = ch()
    c.on_event(alarm("ALARM", "WF-201"))
    c.on_event(alarm("NOTICE", "WF-306"))
    c.on_event(alarm("LOG", "WF-900"))
    step(c)
    p2, nudge = c.api.sent
    assert p2["priority"] == 2 and p2["user"] == "k-owner,k-crew" and "retry" in p2
    assert nudge["priority"] == 0 and nudge["user"] == "k-owner"
    assert c.open


def test_simulated_alarm_never_reaches_a_phone():
    c = ch()
    c.on_event(alarm("EMERGENCY", sim=True))
    step(c)
    assert c.api.sent == [] and c.stats["skipped_sim"] == 1


def test_phone_ack_acks_the_engine_and_names_who():
    clk = Clock()
    c = ch(clock=clk)
    c.on_event(alarm("EMERGENCY"))
    step(c)
    c.api.state["r1"].update(acknowledged=1, acknowledged_by="k-crew", acknowledged_by_device="Crew-cell")
    clk.t = 5
    step(c)
    assert c.engine.acks == []
    clk.t = 11
    step(c)
    assert c.engine.acks == ["pushover:Crew"]
    assert not c.open and any("acked on phone by Crew" in w for w, _ in c.engine.notes)


def test_local_ack_cancels_the_phones_but_a_phone_ack_does_not_echo():
    c = ch()
    c.on_event(alarm("EMERGENCY"))
    step(c)
    c.on_event(Event(2.0, "engine", "ack by pushover:Owner", kind="ack", data={"by": "pushover:Owner"}))
    step(c)
    assert c.api.cancelled == []
    c.on_event(Event(3.0, "engine", "ack by ack pushbutton", kind="ack", data={"by": "ack pushbutton"}))
    step(c)
    assert c.api.cancelled == ["r1"] and not c.open


def test_clear_cancels_repeats_and_tells_the_same_people():
    c = ch()
    c.on_event(alarm("EMERGENCY"))
    step(c)
    c.on_event(Event(4.0, "WF-101", "EMERGENCY cleared", kind="clear", severity="EMERGENCY"))
    step(c)
    assert c.api.cancelled == ["r1"]
    last = c.api.sent[-1]
    assert last["title"].startswith("CLEARED WF-101") and last["priority"] == 0 and last["user"] == "k-owner,k-crew"


def test_clear_before_send_drops_the_queued_p1():
    api = FakePushover()
    api.offline = True
    c = ch(api)
    c.on_event(alarm("EMERGENCY"))
    step(c)
    c.on_event(Event(4.0, "WF-101", "EMERGENCY cleared", kind="clear", severity="EMERGENCY"))
    api.offline = False
    c.clock.t = 1000
    step(c)
    assert [m["priority"] for m in api.sent] == [0]
    assert "not sent at the time" in api.sent[0]["message"] and "High water" in api.sent[0]["message"]


def test_cleared_nudge_still_queued_offline_is_not_sent_stale():
    api, clk = FakePushover(), Clock()
    api.offline = True
    c = ch(api, clock=clk)
    c.on_event(alarm("NOTICE", "WF-004-BOX"))
    step(c)
    c.on_event(Event(4.0, "WF-004-BOX", "NOTICE cleared", kind="clear", severity="NOTICE"))
    api.offline = False
    clk.t = 1000
    step(c)
    assert len(api.sent) == 1
    m = api.sent[0]
    assert m["priority"] == 0 and m["title"].startswith("CLEARED WF-004-BOX") and m["user"] == "k-owner"
    assert "not sent at the time" in m["message"]
    assert c.stats["dropped_cleared"] == 1


def test_delivered_nudge_clear_sends_nothing_more():
    c = ch()
    c.on_event(alarm("NOTICE", "WF-004-BOX"))
    step(c)
    c.on_event(Event(4.0, "WF-004-BOX", "NOTICE cleared", kind="clear", severity="NOTICE"))
    step(c)
    assert [m["priority"] for m in c.api.sent] == [0]


def test_delivered_p2_reraised_offline_then_cleared_gets_the_normal_cleared():
    api, clk = FakePushover(), Clock()
    c = ch(api, clock=clk)
    c.on_event(alarm("ALARM", "WF-312-BMS-ALARM"))
    step(c)
    api.offline = True
    c.on_event(alarm("ALARM", "WF-312-BMS-ALARM"))
    step(c)
    c.on_event(Event(4.0, "WF-312-BMS-ALARM", "ALARM cleared", kind="clear", severity="ALARM"))
    api.offline = False
    clk.t = 1000
    step(c)
    assert [m["priority"] for m in api.sent] == [2, 0]
    assert api.sent[1]["message"] == "ALARM cleared"


def test_clear_during_the_send_keeps_the_in_flight_job_and_the_queue_intact():
    api = FakePushover()
    c = ch(api)
    real_send = api.send

    def send_and_clear(fields, attachment=None):
        if fields["title"].startswith("NOTICE WF-004-BOX"):
            c.on_event(Event(4.0, "WF-004-BOX", "NOTICE cleared", kind="clear", severity="NOTICE"))
        return real_send(fields, attachment=attachment)

    api.send = send_and_clear
    c.on_event(alarm("NOTICE", "WF-004-BOX"))
    c.on_event(alarm("ALARM", "WF-201"))
    step(c)
    assert [m["title"].split(" - ")[0] for m in api.sent] == ["NOTICE WF-004-BOX", "ALARM WF-201"]
    assert len(c.jobs) == 0


def test_offline_send_retries_with_backoff_and_keeps_order():
    api, clk = FakePushover(), Clock()
    api.offline = True
    c = ch(api, clock=clk)
    c.on_event(alarm("EMERGENCY", "WF-101"))
    c.on_event(alarm("ALARM", "WF-201"))
    step(c)
    assert api.sent == [] and c.jobs[0].attempts == 1
    api.offline = False
    clk.t = 1
    step(c)
    assert api.sent == []
    clk.t = 6
    step(c)
    assert [m["priority"] for m in api.sent] == [2, 2]


class FakeSms:
    def __init__(self):
        self.sent = []

    def send_escalation(self, rule, severity, message, names):
        self.sent.append((rule, severity, message, names))


def test_expiry_resends_and_sms_fires_once():
    clk = Clock()
    api = FakePushover()
    sms = FakeSms()
    c = ch(api=api, clock=clk)
    c.sms = sms
    c.on_event(alarm("EMERGENCY"))
    step(c)
    assert "WF-101" in c.open and c.open["WF-101"].resend_count == 0

    api.state["r1"]["expired"] = 1
    clk.t = 11
    step(c)
    assert c.stats["expired"] == 1 and c.stats["resent"] == 1
    assert ("WF-101 EMERGENCY NOT acked on any phone before expiry - escalating to SMS", "EMERGENCY") in c.engine.notes
    assert ("WF-101 EMERGENCY expired - re-sending (cycle 2)", "EMERGENCY") in c.engine.notes
    assert len(sms.sent) == 1

    clk.t = 12
    step(c)
    assert c.stats["sent"] == 2
    assert "WF-101" in c.open and c.open["WF-101"].resend_count == 1
    r2 = c.open["WF-101"].receipt
    assert r2 == "r2"

    api.state[r2]["expired"] = 1
    clk.t = 23
    step(c)
    assert c.stats["expired"] == 2 and c.stats["resent"] == 2
    assert len(sms.sent) == 1


def test_expired_p1_not_resent_after_clear():
    clk = Clock()
    api = FakePushover()
    c = ch(api=api, clock=clk)
    c.on_event(alarm("EMERGENCY"))
    step(c)
    assert "WF-101" in c.open

    c.on_event(Event(2.0, "WF-101", "EMERGENCY cleared", kind="clear", severity="EMERGENCY"))
    assert "WF-101" not in c.open

    assert c.stats["resent"] == 0


def test_config_reads_secrets_file_and_env_wins(tmp_path, monkeypatch):
    f = tmp_path / "pushover.env"
    f.write_text("# c\nPUSHOVER_APP_TOKEN=tok\nPUSHOVER_USER_OWNER=file-owner\nPUSHOVER_USER_CREW=file-b\n", encoding="utf-8")
    assert load_env_file(f)["PUSHOVER_APP_TOKEN"] == "tok"
    monkeypatch.setenv("PUSHOVER_USER_OWNER", "env-owner")
    token, people = from_config({"secrets_file": str(f), "recipients": [
        {"name": "Owner", "key_env": "PUSHOVER_USER_OWNER", "min_severity": "NOTICE"},
        {"name": "Crew", "key_env": "PUSHOVER_USER_CREW"},
        {"name": "Nobody", "key_env": "PUSHOVER_USER_NOBODY"}]})
    assert token == "tok" and [(p.name, p.key) for p in people] == [("Owner", "env-owner"), ("Crew", "file-b")]




def test_each_severity_gets_its_own_sound_and_clears_stay_default():
    api = FakePushover()
    c = CallHome([OWNER], api, FakeEngine(), clock=Clock(), poll=10,
                 sounds={"EMERGENCY": "siren", "ALARM": "tugboat", "NOTICE": "gamelan"})
    for sev, rule in (("EMERGENCY", "WF-101"), ("ALARM", "WF-201"), ("NOTICE", "WF-004-BOX")):
        c.on_event(alarm(sev, rule))
    step(c)
    assert [m.get("sound") for m in api.sent] == ["siren", "tugboat", "gamelan"]
    c.on_event(Event(4.0, "WF-201", "ALARM cleared", kind="clear", severity="ALARM"))
    step(c)
    assert "sound" not in api.sent[-1]


def test_without_sounds_only_p1_has_the_siren():
    api = FakePushover()
    c = CallHome([OWNER], api, FakeEngine(), clock=Clock(), poll=10)
    c.on_event(alarm("EMERGENCY"))
    c.on_event(alarm("NOTICE", "WF-004-BOX"))
    step(c)
    assert [m.get("sound") for m in api.sent] == ["siren", None]


class StatSms(FakeSms):
    def __init__(self, down=False):
        super().__init__()
        self.down, self.stats = down, {"sent": 0, "failed": 0, "dry_run": 0}

    def send_escalation(self, rule, severity, message, names=None):
        self.sent.append((rule, severity, message, names))
        self.stats["failed" if self.down else "sent"] += 1


def fb(c, sms=None, dry_run=False, **kw):
    c.sms = sms
    c.sms_fallback = {"enabled": True, "dry_run": dry_run, "after_s": 600.0, "max_per_hour": 6, "retry_s": 300.0, **kw}
    return c


def run_to(c, clk, t):
    clk.t = t
    step(c)


def test_fallback_pushover_down_then_sms_after_threshold_once():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    c = fb(ch(api=api, clock=clk), sms)
    api.offline = True
    c.on_event(alarm("EMERGENCY"))
    for t in range(0, 599, 30):
        run_to(c, clk, t)
    assert sms.sent == []
    run_to(c, clk, 620)
    assert len(sms.sent) == 1
    rule, sev, msg, names = sms.sent[0]
    assert rule == "WF-101" and "SMS FALLBACK" in msg and "High water" in msg and names == ["Owner", "Crew"]
    for t in range(640, 3000, 20):
        run_to(c, clk, t)
    assert len(sms.sent) == 1
    assert len(c.jobs) == 1


def test_fallback_pushover_ok_means_no_sms():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    c = fb(ch(api=api, clock=clk), sms)
    c.on_event(alarm("EMERGENCY"))
    for t in range(0, 1300, 50):
        run_to(c, clk, t)
    assert api.sent and sms.sent == []


def test_fallback_receiptless_alert_still_falls_back():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    c = fb(ch(api=api, clock=clk), sms)
    api.offline = True
    c.on_event(alarm("EMERGENCY"))
    run_to(c, clk, 1)
    run_to(c, clk, 700)
    assert c.open == {} and len(sms.sent) == 1


def test_fallback_recovery_before_threshold_and_clear_cancel_it():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    c = fb(ch(api=api, clock=clk), sms)
    api.offline = True
    c.on_event(alarm("EMERGENCY"))
    run_to(c, clk, 1)
    run_to(c, clk, 400)
    api.offline = False
    run_to(c, clk, 530)
    run_to(c, clk, 1500)
    assert api.sent and sms.sent == []
    c2 = fb(ch(api=FakePushover(), clock=(k2 := Clock())), StatSms())
    c2.api.offline = True
    c2.on_event(alarm("EMERGENCY"))
    run_to(c2, k2, 1)
    run_to(c2, k2, 300)
    c2.on_event(Event(301.0, "WF-101", "cleared", False, kind="clear", severity="EMERGENCY"))
    run_to(c2, k2, 900)
    assert c2.sms.sent == []


def test_fallback_rate_bound_per_hour():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    c = fb(ch(api=api, clock=clk), sms, max_per_hour=2)
    api.offline = True
    for i in range(4):
        c.on_event(alarm("EMERGENCY", rule=f"WF-10{i}"))
    run_to(c, clk, 1)
    run_to(c, clk, 700)
    run_to(c, clk, 720)
    assert len(sms.sent) == 2
    assert any("SMS fallback held" in n[0] for n in c.engine.notes)
    run_to(c, clk, 700 + 3600)
    assert len(sms.sent) == 4


def test_fallback_dry_run_sends_nothing_but_logs_and_audits():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    rows = []
    c = fb(ch(api=api, clock=clk), sms, dry_run=True)
    c.audit = lambda rule, ref, name, status, detail=None: rows.append((rule, name, status))
    api.offline = True
    c.on_event(alarm("EMERGENCY"))
    run_to(c, clk, 1)
    run_to(c, clk, 700)
    run_to(c, clk, 800)
    assert sms.sent == []
    assert [r for r in rows if r[2] == "sms_fallback_dry_run"] and any("DRY RUN" in n[0] for n in c.engine.notes)
    assert not [r for r in rows if r[2] == "sms_fallback_dry_run"][2:]


def test_fallback_connector_down_retries_later_and_is_audited():
    clk, api, sms = Clock(), FakePushover(), StatSms(down=True)
    rows = []
    c = fb(ch(api=api, clock=clk), sms)
    c.audit = lambda rule, ref, name, status, detail=None: rows.append(status)
    api.offline = True
    c.on_event(alarm("EMERGENCY"))
    run_to(c, clk, 1)
    run_to(c, clk, 700)
    assert len(sms.sent) == 1 and "sms_fallback_failed" in rows
    run_to(c, clk, 800)
    assert len(sms.sent) == 1
    sms.down = False
    run_to(c, clk, 1010)
    assert len(sms.sent) == 2 and "sms_fallback_sent" in rows


def test_fallback_off_without_config_or_for_non_emergency():
    clk, api, sms = Clock(), FakePushover(), StatSms()
    c = ch(api=api, clock=clk)
    c.sms = sms
    api.offline = True
    c.on_event(alarm("EMERGENCY"))
    run_to(c, clk, 1)
    run_to(c, clk, 2000)
    assert sms.sent == []
    c2 = fb(ch(api=FakePushover(), clock=(k2 := Clock())), StatSms())
    c2.api.offline = True
    c2.on_event(alarm("ALARM", rule="WF-102"))
    run_to(c2, k2, 1)
    run_to(c2, k2, 2000)
    assert c2.sms.sent == []
