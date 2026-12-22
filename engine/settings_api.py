"""
Purpose: HTTP routes for the settings store.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel

from .settings import SettingsStore


class SettingUpdate(BaseModel):
    value: Any
    by: str | None = None


class SettingSeed(BaseModel):
    group: str
    name: str
    default: Any
    type: str = "float"
    unit: str | None = None
    description: str | None = None


def register_settings_api(app: FastAPI, store: SettingsStore, writer_dep: Callable) -> None:

    @app.get("/settings")
    async def list_settings(group: str | None = Query(None)):
        if group:
            items = store.group_settings(group)
        else:
            items = store.all_settings()
        return [_row(s) for s in items]

    @app.get("/settings/groups")
    async def list_groups():
        return store.groups()

    @app.get("/settings/{group}/{name}")
    async def get_setting(group: str, name: str):
        s = store.get(group, name)
        if not s:
            raise HTTPException(404, f"setting {group}.{name} not found")
        return _row(s)

    @app.put("/settings/{group}/{name}", dependencies=[Depends(writer_dep)])
    async def update_setting(group: str, name: str, body: SettingUpdate):
        existing = store.get(group, name)
        if not existing:
            raise HTTPException(404, f"setting {group}.{name} not found")
        s = store.set(group, name, body.value, changed_by=body.by)
        return _row(s)

    @app.post("/settings/{group}/{name}/reset", dependencies=[Depends(writer_dep)])
    async def reset_setting(group: str, name: str):
        s = store.reset(group, name, changed_by="api:reset")
        if not s:
            raise HTTPException(404, f"setting {group}.{name} not found")
        return _row(s)

    @app.get("/settings/{group}/{name}/history")
    async def setting_history(group: str, name: str, limit: int = Query(20, ge=1, le=100)):
        s = store.get(group, name)
        if not s:
            raise HTTPException(404, f"setting {group}.{name} not found")
        return store.history(group, name, limit)

    @app.post("/settings/seed", dependencies=[Depends(writer_dep)])
    async def seed_setting(body: SettingSeed):
        s = store.seed(body.group, body.name, body.default,
                       type_hint=body.type, unit=body.unit, description=body.description)
        return _row(s)


def _row(s) -> dict:
    return {
        "id": s.id,
        "group": s.group,
        "name": s.name,
        "ref": s.ref,
        "value": s.value,
        "default": s.default_value,
        "type": s.type,
        "unit": s.unit,
        "description": s.description,
        "updated_at": s.updated_at,
    }
