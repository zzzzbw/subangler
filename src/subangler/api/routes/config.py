"""配置中心路由：读取、批量写入、测试连接、审计、导入导出。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ...auth import require_user
from ...config import DEFAULTS, ConfigError, get_config_store
from ...doctor import probe_flaresolverr, probe_provider

router = APIRouter(prefix="/api/config", tags=["config"], dependencies=[Depends(require_user)])


class ConfigItem(BaseModel):
    key: str
    value: Any
    value_type: str
    sensitive: bool
    description: str = ""
    masked: bool = False


class UpdateRequest(BaseModel):
    values: dict[str, Any]


class TestConnectionRequest(BaseModel):
    provider: str
    api_key: str | None = None
    token: str | None = None


class TestFlareSolverrRequest(BaseModel):
    url: str


class RevealRequest(BaseModel):
    key: str


def _item(key: str, entry: Any, store: Any) -> ConfigItem:
    value = store.get(key)
    return ConfigItem(
        key=key,
        value=value,
        value_type=entry.value_type,
        sensitive=entry.sensitive,
        description=entry.description,
        masked=entry.sensitive and bool(value),
    )


@router.get("")
def list_config() -> dict[str, Any]:
    store = get_config_store()
    return {
        "version": store.version,
        "items": [_item(key, entry, store) for key, entry in DEFAULTS.items()],
    }


@router.patch("")
def update_config(payload: UpdateRequest, user: dict = Depends(require_user)) -> dict[str, Any]:
    store = get_config_store()
    try:
        changed = store.update_many(payload.values, operator=user["username"])
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"changed": changed, "version": store.version, "restart_required": False}


@router.get("/audit")
def audit_log(limit: int = 100) -> dict[str, Any]:
    return {"items": get_config_store().audit_log(limit=min(limit, 500))}


@router.get("/export")
def export_config() -> dict[str, Any]:
    return get_config_store().export()


@router.post("/import")
def import_config(values: dict[str, Any], user: dict = Depends(require_user)) -> dict[str, int]:
    return {"imported": get_config_store().import_config(values, operator=user["username"])}


@router.post("/reveal")
def reveal_config(payload: RevealRequest) -> dict[str, Any]:
    """按需返回敏感配置明文；列表接口永远只给掩码。"""
    entry = DEFAULTS.get(payload.key)
    if entry is None:
        raise HTTPException(status_code=404, detail="未知配置项")
    if not entry.sensitive:
        raise HTTPException(status_code=400, detail="该配置项不是敏感项")
    value = get_config_store().get_secret(payload.key)
    return {"key": payload.key, "value": value, "configured": bool(value)}


@router.post("/test-flaresolverr")
def test_flaresolverr(payload: TestFlareSolverrRequest) -> dict[str, Any]:
    """探测填写的 FlareSolverr 地址是否可用；仅提示，不写库、不拦截保存。"""
    ok, detail = probe_flaresolverr(payload.url, timeout=8)
    return {"ok": ok, "detail": detail}


@router.post("/test-connection")
def test_connection(payload: TestConnectionRequest) -> dict[str, Any]:
    """字幕源连接测试；与系统自检、字幕源页测试按钮共用 probe_provider()。"""
    ok, detail = probe_provider(payload.provider)
    return {"ok": ok, "status_code": None, "detail": detail}
