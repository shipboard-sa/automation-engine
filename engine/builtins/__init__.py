"""
Purpose: Built-in services (stateful behaviour configured by engine.yml, not by rule rows).
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from .ais_follow import AisFollow
from .ais_silent import AisSilent
from .ais_vessel_watch import AisVesselWatch
from .alert_chain import AlertChain
from .colregs_watch import ColregsWatch
from .alert_hygiene import AlertHygiene
from .bilge_tracker import BilgeTracker
from .bmscan_reset import BmsCanReset
from .departure import DepartureReadiness
from .annunciation import Annunciator
from .blackbox_snapshot import BlackboxSnapshot
from .daily_log import DailyLogDigest
from .deck_alarm import DeckAlarm
from .dinghy_alarm import DinghyAlarm
from .forward import Forwarder
from .heartbeat import Heartbeat
from .missed_tap import MissedTap
from .fence import SlipFence
from .hours_feed import HoursFeed
from .mode import MODES, BoatMode
from .offshore_watch import OffshoreWatch
from .route_plan import RoutePlanStore
from .starlink_outage_log import StarlinkOutageLog

__all__ = ["AisFollow", "MissedTap", "AisSilent", "AisVesselWatch", "AlertChain", "AlertHygiene", "Annunciator", "BilgeTracker", "BmsCanReset", "BlackboxSnapshot", "ColregsWatch", "DailyLogDigest", "DeckAlarm", "DepartureReadiness", "DinghyAlarm", "Forwarder", "Heartbeat", "BoatMode", "MODES", "OffshoreWatch", "RoutePlanStore", "SlipFence", "HoursFeed", "StarlinkOutageLog"]
