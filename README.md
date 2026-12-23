# Automation Engine

> ## WARNING - read before running this
>
> **This code can stop engines and switch relays.** Wired to real equipment, a bug,
> a wrong configuration or a wiring mistake can stop your propulsion when you need
> it, start or keep running a load that should be off, or fail to raise an alarm.
>
> This is **one boat's system**, published so others can read and run it. It is
> offered **as is, with no warranty and no support**. It is not certified for any
> marine, safety or regulatory use.
>
> **You are responsible** for your wiring, fail-safes, manual overrides, testing and
> safety. Do not connect it to anything that matters until you have proven, on the
> bench and with the computer switched off and crashed, that your boat stays safe.

A rules-as-data engine for marine vessel automation. Generic code evaluates
YAML rule definitions against live sensor data and drives relay outputs through
a single safety gate. Everything boat-specific lives in data files, not code.

This repo holds the **engine code, architecture and rule language** of the system.
The engine is a Python asyncio process that:

1. Reads sensors via adapters (Modbus RTU/TCP, SignalK, MQTT, RS-485)
2. Maintains a signal table (latest value + timestamp + staleness)
3. Evaluates YAML rules every 250 ms (or on digital-input change)
4. Routes action requests through a single arbiter (the safety gate)
5. Drives relay outputs, alarms, notifications, and logbook events

## Design principles

1. **The alarm panel is primary and standalone.** If the automation computer
   dies, the boat is back at passive-alarm behaviour and the panel says so.
2. **Automation is advisory; its failure is announced.** The crew always has
   the final say. Automated actions are meant to have a copper override. The
   exceptions are the engine-room fire stops and the fresh-water pump cut,
   which have **none**, by design: a fire stops the engines whether or not
   anyone agrees, and a detected leak cuts the fresh-water pump (it fails
   safe: dead computer = pump on).
3. **Manual control stays in copper.** Every automated load, except the two
   named in principle 2, has a physical switch that works with no software.
4. **Fail-safe direction is chosen per output.** Engine kills: NC contacts
   in series (dead computer = engine runs). Emergency loads: fed ahead of
   the breaker panel.
5. **I/O assignments are data.** One master table maps every Modbus channel
   to a function name. Code uses names, never addresses.
6. **Boring and debuggable.** Everything diagnosable from the nav station
   with a multimeter and no internet.

## Running it

The engine is in `engine/`. It has been tried with Python 3.14 only. With the example
configuration it runs with no hardware: no bus, no SignalK, nothing written
anywhere outside this folder.

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt          # Windows: .venv\Scripts\pip
.venv/bin/python -m engine check --data examples/runnable
.venv/bin/python -m engine run --data examples/runnable --api 127.0.0.1:8200
```

Then open `http://127.0.0.1:8200/status`. Set `ENGINE_API_TOKEN` to enable writes
(acknowledge, mode, simulate). Suspending the
rules from the relay-test page also needs `ENGINE_SUSPEND_PASSWORD`. Tests: `pip install -r requirements-dev.txt`, then
`python -m pytest`.

Connecting hardware (`--bus`, `--signalk`) is where the warning at the top applies.
A host writes no relay until you run `python -m engine promote`.

**Phone alerts.** `python -m engine run ... --notify` sends alerts to your phone through
Pushover, with ntfy and SMS as backups; see the `callhome:`, `ntfy:` and `sms:` sections of
`examples/runnable/engine.yml`. Keys and tokens come from the environment, never from the
file. SMS needs a cellular router with a SIM (the connector is written for GL.iNet 4.x
firmware, e.g. the GL-X3000). Credit for that protocol is in `NOTICE`.

**What is not here.** This is a subset of the system on the boat. Camera, router, satellite dish, battery-monitor write-back, AIS
transmit control, audit database and maintenance-app adapters are left out, so
some built-ins described below do nothing here. The YAML files directly in
`examples/` illustrate the rule language and **do not load** in this engine; use
`examples/runnable/`.

## Repo structure

```
engine/                  The rules engine (Python package)
tests/                   Engine tests
spec/
  Architecture.md        Layered architecture, data flows, integration patterns
  Rules-Language.md      The rules-as-data format: signals, conditions, actions
  Engine-Design.md       Engine shape, evaluation loop, safety semantics, API
  Workflows.md           Workflow methodology: levels, conventions, card template
examples/
  engine.yml             Engine configuration (built-ins, heartbeat, mode)
  signals.yml            Signal catalog (sources, rates, max ages)
  rules.yml              Example rules (bilge, engine flow, low battery)
  io_master.yml          I/O module and channel definitions
  runnable/              Minimal configuration this engine loads and runs
tools/
  audit-viewer/          Browser-based audit log viewer (decisions, signal history, relay proof, timeline)
  deploy-api/            FastAPI deploy bridge — validates, writes, git-commits, and hot-reloads config
  io-editor/             I/O master table editor — full device library, state/class badges, inline editing
  rules-editor/          Rules editor — sentence builder, condition-type syntax coloring, rule wizard
  signals-editor/        Signal catalog editor — prefix grouping, type inference, live-value display
```

## The rules language (quick look)

```yaml
- id: WF-201
  when: {sk.engine_rpm: {above: 500, for: 30s}}
  if:   {io.raw_water_flow: {is: false, for: 15s}}
  do:
    alarm: {severity: EMERGENCY}
    message: "EMERGENCY Raw-water flow lost - check strainer / impeller"
    after_unacked: {in: 15s, do: {set: {io.engine_stop: on}}}
  clear: manual
```

Rules are YAML rows. The engine validates every row at load; a bad row
is rejected. Adding or tuning an alarm means editing a row and reloading,
with no code change.

See [spec/Rules-Language.md](spec/Rules-Language.md) for the full format.

## Adapting to your vessel

1. **Define your I/O** in `io_master.yml` — one row per Modbus channel
   with its function name, class (MONITOR / ASSIST / PROTECT), and
   fail-safe direction.
2. **Map your signals** in `signals.yml` — each signal names its source
   (SignalK path, Modbus function, MQTT topic) and its staleness threshold.
3. **Write your rules** in `rules.yml` — one row per alarm or automation
   behaviour, using the primitives documented in the rules language spec.
4. **Configure the engine** in `engine.yml` — heartbeat output, mode
   thresholds, notification recipients, alert forwarding.

## Tools

The `tools/` directory contains browser-based editors and viewers that
connect to the engine's deploy API or read data files directly.

- **Audit Viewer** — four-tab browser for the engine's audit trail: decisions
  (with input values), signal history (with inline SVG chart), relay proof
  (readback confirmation), and a unified timeline. Connects to a PostgreSQL
  reporting schema or loads local JSONL files for offline use.
- **Deploy API** — a thin FastAPI service that receives edited YAML from the
  browser editors, validates it, writes to the data directory and git-commits,
  then hot-reloads rules (or advises a restart for signals/io_master changes).
- **I/O Editor** — full device library view of io_master.yml. Shows every
  physical slot (assigned and unassigned) with state badges, class badges, and
  module grouping. Inline editing of state, class, function, wiring notes.
  Auto-creates `io.*` signals for newly assigned DI/AI ports.
- **Rules Editor** — syntax-aware viewer and editor for rules.yml. Renders
  each rule as a human-readable sentence with condition-type coloring
  (threshold, state, timer, rate, diff, latch). Includes a step-by-step
  rule wizard, inline threshold tuning, YAML preview with syntax highlighting,
  and deploy to the running engine.
- **Signals Editor** — viewer and editor for the signal catalog. Prefix
  grouping, type inference badges (bool/real/string/position), live-value
  polling from the engine API, and a builder for new signals with
  prefix-specific defaults.

All tools run as single-page HTML+JS apps (no build step). They load YAML
via js-yaml from CDN and talk to the deploy API for writes.

## NMEA 2000 switch bank integration

The engine exposes relay functions as an N2K switch bank (PGN 127501 status /
PGN 127502 command). This lets any NMEA 2000 MFD (Garmin, B&G, Raymarine)
display soft switches that the crew can tap to toggle automation-controlled
relays — anchor wash pump, deck lights, etc.

The crew toggle path (`POST /switch` or PGN 127502 command) goes through the
same arbiter safety gate as rules: circuit state, class permission, and
read-only module checks all apply. When the crew toggles a relay ON, the
arbiter records a `crew:<source>` ownership hold that outranks automation
rules. Toggling OFF releases the hold, returning the relay to automation
control.

## What's New

### December 2026

- **Anchor watch observability** — periodic state re-affirmation writes anchor watch state to history at fixed intervals, enabling overnight reconstruction of the full anchor-drag timeline; new `/api/state-series` endpoint serves the data.
- **Active route overlay** — reads the active route from SignalK and renders it as a dashed line on the track page; clears automatically when navigation ends.
- **AIS nav-status follow** — the engine auto-maintains the vessel's own AIS navigation status (moored, anchored, underway) based on mode taps, so the transponder stays correct without manual VHF DSC updates.
- **Fuel filter time-to-change** — two new rules (NOTICE when the Racor element reaches a predicted replacement date, ALARM when it is imminent) derived from fuel flow rate and accumulated hours.
- **Sticky acknowledgment** — when an alarm re-raises at the same severity while the crew's earlier ack is still valid, the ack carries forward instead of re-enunciating.
- **Anti-gust windowing** — wind alarm thresholds now use a floor duration on rise and a cool-off period on the absolute threshold, preventing gusts from cycling the alarm.
- **COLREGS boat-mode suppression** — collision watch automatically suppresses when the vessel is in ANCHOR or DOCK mode, reducing false alerts at rest.
- **Crew presence tap input** — a second input (`aboard.tap`) from the cockpit or anchor box prevents false "nobody aboard" when a crew member's phone is below while they are on deck.

### November 2026

- **Offshore fault detection (live)** — monitor connectivity to upstream services; throttle polling and pause data sync when the vessel is offshore, resume automatically on return to coastal coverage.
- **Mutual-watch service** — heartbeat exchange between the automation host and a companion PC; escalate through notifications when either side goes silent.
- **Boat MCP server** — 22 read-only tools that let external AI assistants query engine state, signal values, history, and alarms without touching the running system.
- **COLREGS collision watch** — AIS-based collision screening with CPA/TCPA thresholds; alerts the watch when a target enters the guard zone.
- **AIS silent detection** — monitor fleet transponders and alert when a tracked vessel stops transmitting.
- **Monotonic clock fix** — watchkeeper stage timers switched from wall clock to monotonic time, eliminating drift across NTP corrections and timezone changes.
- **ntfy notification publisher** — persistent outbox with ntfy delivery; unacked emergencies escalate through multiple channels (push, SMS, re-send loop).
- **Settings resolver + settings API** — tune signal thresholds and rule parameters at runtime without code changes; settings stored in the history database, exposed via REST.
- **Deploy API + browser-based editors** — FastAPI deploy bridge that validates YAML, git-commits, and hot-reloads rules. Browser editors for I/O assignments, rules (sentence builder, condition-type coloring, step-by-step wizard), signals (type badges, live-value polling), and an audit-trail viewer.
- **Watchdog crash-loop detection** — detect and report container restart loops instead of silently cycling.
- **Notification debounce** — hold-time filter on forwarded alerts to suppress flapping notifications.

### October 2026

- **SMS escalation** — route emergency alerts to SMS via the vessel's LTE router; completes the push → SMS → re-send escalation chain.
- **History database + read API** — time-series storage for signals, engine trends, and the audit trail; read API serves downstream consumers and the MCP server.
- **Offshore watch builtin** — detect when the vessel leaves coastal connectivity and stage pre-configured actions (DNS blocking, sync pause, polling throttle).
- **Bilge pump donut detection** — Hall-effect current donuts replace inline current measurement for bilge pump monitoring; supports cycling, long-run, and high-current alarm patterns.
- **SocketCAN relay write** — NMEA 2000 relay control via SocketCAN transport, replacing the SignalK PUT path for lower latency.
- **BMS-CAN auto-reset** — automatic recovery from battery management bus communication dropouts.
- **Daily log digest** — built-in daily summary of engine activity and system events.
- **Departure readiness check** — pre-departure checklist computation from live signal and rule state.
- **Camera event scoping** — blackbox camera grabs scoped to security-relevant events only, reducing storage churn.

## Related repos

| Repo | What |
|---|---|
| [guide](https://github.com/shipboard-sa/guide) | New owner's entry point — how to start |
| [wiring-io](https://github.com/shipboard-sa/wiring-io) | YAML wiring sheets + ladder diagram renderer |
| [vessel-ops](https://github.com/shipboard-sa/vessel-ops) | Maintenance, inventory, logbook (FastAPI + React) |
| [alarm-panel](https://github.com/shipboard-sa/alarm-panel) | Standalone alarm panel PCB (EasyEDA) |
| [anchor-alarm](https://github.com/shipboard-sa/anchor-alarm) | ESP32 anchor watch + automation health display |
| [passage-planner](https://github.com/shipboard-sa/passage-planner) | Weather routing and passage planning |
| [music-player](https://github.com/shipboard-sa/music-player) | Offline music player for Jellyfin |

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgements

See [ACKNOWLEDGEMENTS.md](ACKNOWLEDGEMENTS.md) for the work and ideas that inspired this design.
