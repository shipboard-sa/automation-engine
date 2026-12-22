"""
Purpose: Settings store for thresholds that rules reference as setting:group.name|default.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("engine.settings")

SCHEMA_VERSION = 1
SETTING_REF = re.compile(r"^setting:([a-z][a-z0-9_]*)\.([a-z][a-z0-9_.]+)$")

_DDL = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    grp TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    default_value TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'float'
        CHECK(type IN ('float', 'int', 'str', 'bool')),
    unit TEXT,
    description TEXT,
    updated_at REAL NOT NULL,
    UNIQUE(grp, name)
);

CREATE INDEX IF NOT EXISTS idx_settings_grp ON settings(grp);

CREATE TABLE IF NOT EXISTS settings_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    setting_id INTEGER NOT NULL REFERENCES settings(id),
    old_value TEXT NOT NULL,
    new_value TEXT NOT NULL,
    changed_at REAL NOT NULL,
    changed_by TEXT
);
"""


@dataclass
class Setting:
    id: int
    group: str
    name: str
    value: Any
    default_value: Any
    type: str
    unit: str | None
    description: str | None
    updated_at: float

    @property
    def ref(self) -> str:
        return f"setting:{self.group}.{self.name}"


def _cast(raw: str, typ: str) -> Any:
    if typ == "float":
        return float(raw)
    if typ == "int":
        return int(raw)
    if typ == "bool":
        return raw.lower() in ("true", "1", "yes")
    return raw


def _to_str(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _infer_type(val: Any) -> str:
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "float"
    return "str"


class SettingsStore:

    def __init__(self, path: str | Path = "var/settings.sqlite",
                 clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._conn = sqlite3.connect(str(self.path), isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()
        self._cache: dict[str, Setting] | None = None

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='settings_meta'")
        if not cur.fetchone():
            cur.executescript(_DDL)
            cur.execute("INSERT INTO settings_meta (key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),))
            log.info("settings: schema v%d created at %s", SCHEMA_VERSION, self.path)

    def close(self) -> None:
        self._conn.close()

    def _invalidate(self) -> None:
        self._cache = None

    def _load_cache(self) -> dict[str, Setting]:
        if self._cache is not None:
            return self._cache
        rows = self._conn.execute(
            "SELECT id, grp, name, value, default_value, type, unit, description, updated_at "
            "FROM settings").fetchall()
        self._cache = {}
        for r in rows:
            s = Setting(r[0], r[1], r[2], _cast(r[3], r[5]), _cast(r[4], r[5]),
                        r[5], r[6], r[7], r[8])
            self._cache[s.ref] = s
        return self._cache

    def get(self, group: str, name: str) -> Setting | None:
        cache = self._load_cache()
        return cache.get(f"setting:{group}.{name}")

    def get_value(self, group: str, name: str) -> Any:
        s = self.get(group, name)
        return s.value if s else None

    def set(self, group: str, name: str, value: Any, *, changed_by: str | None = None) -> Setting:
        now = self.clock()
        existing = self.get(group, name)
        val_str = _to_str(value)
        if existing:
            old_str = _to_str(existing.value)
            self._conn.execute(
                "UPDATE settings SET value=?, updated_at=? WHERE id=?",
                (val_str, now, existing.id))
            self._conn.execute(
                "INSERT INTO settings_history (setting_id, old_value, new_value, changed_at, changed_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (existing.id, old_str, val_str, now, changed_by))
            self._invalidate()
            log.info("settings: %s.%s = %s (was %s)", group, name, val_str, old_str)
        else:
            typ = _infer_type(value)
            cur = self._conn.execute(
                "INSERT INTO settings (grp, name, value, default_value, type, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (group, name, val_str, val_str, typ, now))
            self._invalidate()
            log.info("settings: created %s.%s = %s (type %s)", group, name, val_str, typ)
        return self.get(group, name)

    def seed(self, group: str, name: str, default: Any, *,
             type_hint: str | None = None, unit: str | None = None,
             description: str | None = None) -> Setting:
        existing = self.get(group, name)
        if existing:
            return existing
        now = self.clock()
        typ = type_hint or _infer_type(default)
        val_str = _to_str(default)
        self._conn.execute(
            "INSERT INTO settings (grp, name, value, default_value, type, unit, description, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (group, name, val_str, val_str, typ, unit, description, now))
        self._invalidate()
        return self.get(group, name)

    def reset(self, group: str, name: str, *, changed_by: str | None = None) -> Setting | None:
        existing = self.get(group, name)
        if not existing:
            return None
        return self.set(group, name, existing.default_value, changed_by=changed_by)

    def all_settings(self) -> list[Setting]:
        return list(self._load_cache().values())

    def group_settings(self, group: str) -> list[Setting]:
        return [s for s in self._load_cache().values() if s.group == group]

    def groups(self) -> list[str]:
        rows = self._conn.execute("SELECT DISTINCT grp FROM settings ORDER BY grp").fetchall()
        return [r[0] for r in rows]

    def history(self, group: str, name: str, limit: int = 20) -> list[dict]:
        s = self.get(group, name)
        if not s:
            return []
        rows = self._conn.execute(
            "SELECT old_value, new_value, changed_at, changed_by "
            "FROM settings_history WHERE setting_id=? ORDER BY changed_at DESC LIMIT ?",
            (s.id, limit)).fetchall()
        return [{"old": r[0], "new": r[1], "at": r[2], "by": r[3]} for r in rows]

    def resolve_yaml(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self._resolve_ref(obj)
        if isinstance(obj, dict):
            return {k: self.resolve_yaml(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.resolve_yaml(v) for v in obj]
        return obj

    def _resolve_ref(self, val: str) -> Any:
        if not val.startswith("setting:"):
            return val
        parts = val.split("|", 1)
        ref_str = parts[0]
        default_str = parts[1] if len(parts) > 1 else None
        m = SETTING_REF.match(ref_str)
        if not m:
            log.warning("settings: bad reference '%s'", val)
            return val
        group, name = m.group(1), m.group(2)
        s = self.get(group, name)
        if s:
            return s.value
        if default_str is not None:
            try:
                default = float(default_str)
            except ValueError:
                default = default_str
            self.seed(group, name, default)
            return default
        log.warning("settings: unresolved '%s' (no DB value and no inline default)", val)
        return val
