"""
Purpose: Rule state machine and arbiter tests.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: python -m pytest
"""
import copy

import pytest
import yaml

from engine.arbiter import Arbiter, IoPolicy
from engine.rules import RuleSet, State
from engine.signals import SignalTable

SIGNALS = {"sk.rpm": 5, "io.flow": 2, "io.hw_salon": 2, "cerbo.soc": 30}

IO_MASTER = {"relays": [
    {"ch": "S3-R1", "function": "yanmar_stop_flow_smoke", "class": "PROTECT"},
    {"ch": "S6-R4", "function": "water_heater_enable", "class": "ASSIST"},
    {"ch": "S6-R8", "function": "batteryprotect_ok_to_discharge", "class": "ASSIST"},
    {"ch": "S6-R2", "function": "wakespeed_alarm_to_panel", "class": "INFORM"},
    {"ch": "S3-R7", "function": "spare"},
]}

RULES = yaml.safe_load("""
- id: WF-201
  mode: live
  when: {sk.rpm: {above: 500, for: 30s}}
  if:   {io.flow: {is: false, for: 15s}}
  do:
    alarm: {severity: EMERGENCY}
    message: "EMERGENCY Yanmar raw-water flow lost"
    after_unacked: {in: 15s, do: {set: {io.yanmar_stop_flow_smoke: on}}}
  inhibited_by: [WF-007]
  clear: manual

- id: WF-101
  mode: live
  if: {io.hw_salon: {is: true}}
  do:
    alarm: {severity: EMERGENCY}
    message: {choose: [{if: {active: WF-201}, text: "EMERGENCY High water - engine flow also lost"},
                       {text: "EMERGENCY High water - salon"}]}

- id: WF-007
  mode: live
  if: {active: WF-101}
  do:
    inhibits: [WF-201, io.batteryprotect_ok_to_discharge]
    set: {io.water_heater_enable: off}
    alarm: {severity: NOTICE}
    message: "NOTICE switch off non-essential loads"

- id: WF-316
  mode: live
  if: {io.flow: {stale: 3s}}
  when: {sk.rpm: {above: 500}}
  do:
    alarm: {severity: ALARM}
    message: "ALARM Yanmar flow sensor silent"
""")


class Rig:

    def __init__(self, rules=RULES, read_only=()):
        self.t = SignalTable()
        for n, a in SIGNALS.items():
            self.t.define(n, a)
        self.rs = RuleSet(copy.deepcopy(rules), set(SIGNALS))
        self.arb = Arbiter(IoPolicy.from_io_master(IO_MASTER, set(read_only)))
        self.arb.validate(self.rs)
        self.done = []

    def run(self, start, end, **signals):
        now = start
        while now <= end + 1e-9:
            for k, v in signals.items():
                self.t.update(k.replace("__", "."), v, now)
            self.done += self.arb.decide(self.rs.tick(self.t, now), self.rs, now)
            now = round(now + 0.25, 2)
        return now

    def decisions(self, rule=None, kind=None):
        return [d for d in self.arb.audit
                if (rule is None or d.rule == rule) and (kind is None or d.kind == kind)]


ENGINE_ON = dict(sk__rpm=1200, io__hw_salon=False)


def test_wf201_alarm_then_kill_when_unacked():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 55.25, io__flow=False, **ENGINE_ON)
    assert [d.outcome for d in g.decisions("WF-201", "alarm")] == ["executed"]
    assert g.rs.rules["WF-201"].state is State.ACTIVE
    g.run(55.5, 70.25, io__flow=False, **ENGINE_ON)
    kill = g.decisions("WF-201", "set")
    assert len(kill) == 1 and kill[0].outcome == "executed"
    assert g.arb.owners["yanmar_stop_flow_smoke"] == ("WF-201", True)


def test_wf201_ack_prevents_kill():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 55.25, io__flow=False, **ENGINE_ON)
    assert g.rs.ack_all() == ["WF-201"]
    g.run(55.5, 90, io__flow=False, **ENGINE_ON)
    assert g.decisions("WF-201", "set") == []


def test_not_armed_below_rpm_or_before_prime_delay():
    g = Rig()
    g.run(0, 60, sk__rpm=300, io__flow=False, io__hw_salon=False)
    g.run(60.25, 80, io__flow=False, **ENGINE_ON)
    assert g.decisions("WF-201", "alarm") == []


def test_flood_lockout_blocks_the_kill_but_not_the_alarm():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 55.0, io__flow=False, **ENGINE_ON)
    g.run(55.5, 75, io__flow=False, sk__rpm=1200, io__hw_salon=True)
    kill = g.decisions("WF-201", "set")
    assert kill and all(d.outcome == "refused" and "lockout" in d.reason for d in kill)
    assert "yanmar_stop_flow_smoke" not in g.arb.owners
    assert [d.outcome for d in g.decisions("WF-101", "alarm")] == ["executed"]
    assert g.arb.owners["water_heater_enable"] == ("WF-007", False)


def test_flood_message_variant_uses_rule_state():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 55.25, io__flow=False, **ENGINE_ON)
    g.run(55.5, 56, io__flow=False, sk__rpm=1200, io__hw_salon=True)
    msg = g.decisions("WF-101", "alarm")[0].payload["message"]
    assert msg == "EMERGENCY High water - engine flow also lost"


def test_assist_releases_when_flood_clears():
    g = Rig()
    g.run(0, 5, io__flow=True, sk__rpm=0, io__hw_salon=True)
    assert "water_heater_enable" in g.arb.owners
    g.run(5.25, 7, io__flow=True, sk__rpm=0, io__hw_salon=False)
    rel = g.decisions("WF-007", "release")
    assert rel and rel[-1].outcome == "executed"
    assert "water_heater_enable" not in g.arb.owners


def test_manual_clear_latches_until_human_reset():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 71, io__flow=False, **ENGINE_ON)
    g.run(71.25, 80, io__flow=True, **ENGINE_ON)
    assert g.rs.rules["WF-201"].state is State.ACTIVE
    reqs = g.rs.reset("WF-201")
    g.arb.decide(reqs, g.rs, 80.1)
    assert "yanmar_stop_flow_smoke" not in g.arb.owners
    assert g.rs.rules["WF-201"].state is State.IDLE


def test_dry_run_takes_no_action():
    rules = copy.deepcopy(RULES)
    rules[0]["mode"] = "dry_run"
    g = Rig(rules)
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 71, io__flow=False, **ENGINE_ON)
    assert {d.outcome for d in g.decisions("WF-201")} == {"dry_run"}
    assert g.arb.owners == {}


def test_simulated_input_never_drives_protect_live():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.t.simulate("io.flow", False, now=40.1, duration=120, by="test")
    g.run(40.25, 71, **ENGINE_ON)
    alarm = g.decisions("WF-201", "alarm")[0]
    assert alarm.outcome == "executed" and alarm.simulated
    kill = g.decisions("WF-201", "set")[0]
    assert kill.outcome == "dry_run" and "simulated" in kill.reason
    assert g.arb.owners == {}


def test_stale_flow_feed_never_kills_but_raises_sensor_silent():
    g = Rig()
    g.run(0, 40, io__flow=True, **ENGINE_ON)
    g.run(40.25, 80, **ENGINE_ON)
    assert g.decisions("WF-201") == []
    assert [d.outcome for d in g.decisions("WF-316", "alarm")] == ["executed"]


def test_read_only_module_refuses_writes():
    g = Rig(read_only={"S6"})
    g.run(0, 2, io__flow=True, sk__rpm=0, io__hw_salon=True)
    d = g.decisions("WF-007", "set")[0]
    assert d.outcome == "refused" and "read-only" in d.reason


HEAT = yaml.safe_load("""
- id: HEAT
  mode: live
  if: {cerbo.soc: {above: 90}}
  do: {set: {io.water_heater_enable: on}}
- id: HEAT2
  mode: live
  if: {cerbo.soc: {above: 95}}
  do: {set: {io.water_heater_enable: off}}
""")


def test_lockout_preempts_a_convenience_rule():
    g = Rig(copy.deepcopy(RULES) + HEAT[:1])
    g.run(0, 2, io__flow=True, sk__rpm=0, io__hw_salon=True, cerbo__soc=95)
    assert ("HEAT", "executed") in {(d.rule, d.outcome) for d in g.decisions(kind="set")}
    assert g.arb.owners["water_heater_enable"] == ("WF-007", False)


def test_conflict_same_rank_is_refused():
    g = Rig(copy.deepcopy(RULES) + HEAT)
    g.run(0, 1, io__flow=True, sk__rpm=0, io__hw_salon=False, cerbo__soc=99)
    outcomes = {(d.rule, d.outcome) for d in g.decisions(kind="set")}
    assert outcomes == {("HEAT", "executed"), ("HEAT2", "refused")}


@pytest.mark.parametrize("patch, msg", [
    (lambda r: r[0].pop("clear"), "needs clear: manual"),
    (lambda r: r[2]["do"].update({"set": {"io.wakespeed_alarm_to_panel": "on"}}), "not settable"),
    (lambda r: r[0].update({"inhibited_by": ["WF-999"]}), "unknown rule"),
    (lambda r: r[2]["do"].update({"inhibits": ["io.nope"]}), "unknown io function"),
])
def test_unsafe_rule_sets_rejected_at_load(patch, msg):
    rules = copy.deepcopy(RULES)
    patch(rules)
    with pytest.raises(ValueError, match=msg):
        Rig(rules)
