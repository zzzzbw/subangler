"""Provider 看板路由：源清单、健康/配额状态、启停与优先级、连接测试。

原生 Provider 清单来自 Subliminal entry point 自动发现；自建源来自 factory 描述。
所有操作走配置中心，即时生效、留审计。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ...auth import require_user
from ...config import get_config_store, normalize_provider_name, rate_limit_for
from ...doctor import probe_provider
from ...core.quota import QuotaManager
from ...providers.custom.factory import (
    CUSTOM_PROVIDER_NAMES,
    build_custom_provider,
    provider_descriptors,
)
from ...core.subliminal_adapter import SUBLIMINAL_PLUGINS, to_plugin_name

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/providers", tags=["providers"], dependencies=[Depends(require_user)])

# provider -> 凭证字段列表：供字幕源页直接管理凭证（显示/编辑/保存）。
# test_provider 为 /api/config/test-connection 支持的 provider 名；None 表示不支持单独探测。
_CREDENTIAL_FIELDS: dict[str, list[dict[str, Any]]] = {
    "opensubtitlescom": [
        {"key": "credentials.opensubtitles_api_key", "label": "API Key", "test_provider": "opensubtitles_com"},
        {"key": "credentials.opensubtitles_username", "label": "用户名", "test_provider": None},
        {"key": "credentials.opensubtitles_password", "label": "密码", "test_provider": None},
    ],
    "assrt": [
        {"key": "credentials.assrt_token", "label": "Token", "test_provider": "assrt"},
    ],
    "subdl": [
        {"key": "credentials.subdl_api_key", "label": "API Key", "test_provider": "subdl"},
    ],
    "zimuku": [
        {"key": "credentials.zimuku_cookies", "label": "Cookies（可选）", "test_provider": None},
    ],
}
# 别名指向同一组凭证字段（原生源经 _canonical 规范化后落到 opensubtitlescom）。
for _alias in ("opensubtitlescomvip", "opensubtitles_com", "opensubtitlescom_vip"):
    _CREDENTIAL_FIELDS[_alias] = _CREDENTIAL_FIELDS["opensubtitlescom"]


def _quota() -> QuotaManager:
    store = get_config_store()
    return QuotaManager(str(store.db_path))


def _canonical(name: str) -> str:
    """统一 provider 名为规范名（如 opensubtitles_com -> opensubtitlescom），避免出现重复卡片。"""
    return to_plugin_name(name)


def _all_provider_names() -> list[str]:
    store = get_config_store()
    enabled = list(store.get("providers.enabled") or [])
    order = list(store.get("providers.priority") or [])
    raw = [*(order or enabled), *enabled, *CUSTOM_PROVIDER_NAMES, *sorted(SUBLIMINAL_PLUGINS)]
    result: list[str] = []
    for name in raw:
        canonical = _canonical(name)
        if canonical not in result:
            result.append(canonical)
    return result


@router.get("")
def list_providers() -> dict:
    store = get_config_store()
    quota = _quota()
    enabled = {_canonical(n) for n in (store.get("providers.enabled") or [])}
    priority = [_canonical(p) for p in (store.get("providers.priority") or [])]
    rate_limits = dict(store.get("providers.rate_limit") or {})
    custom_meta = {d["name"]: d for d in provider_descriptors()}

    health = {h["provider"]: h for h in quota.all_health()}
    # 显式配置过的源（归一化 key），用于标记 is_default。
    explicit_limits = {normalize_provider_name(str(k)) for k in rate_limits}
    items: list[dict[str, Any]] = []
    for name in _all_provider_names():
        meta = custom_meta.get(name, {})
        is_custom = name in custom_meta
        h = health.get(name, {"state": "OK", "fail_count": 0, "cooldown_until": None, "wait_until": None})
        cred_fields = [
            {
                "key": f["key"],
                "label": f["label"],
                "test_provider": f["test_provider"],
                "masked": str(store.get(f["key"]) or ""),  # 敏感项仅返回掩码
                "configured": bool(store.get_secret(f["key"])),
            }
            for f in _CREDENTIAL_FIELDS.get(name, [])
        ]
        cred_key = meta.get("credential_key")
        if cred_fields:
            credential_configured = any(f["configured"] for f in cred_fields)
        elif cred_key:
            credential_configured = bool(store.get_secret(cred_key))
        else:
            credential_configured = None
        items.append({
            "name": name,
            "display_name": meta.get("display_name", name),
            "kind": "custom" if is_custom else "native",
            "languages": meta.get("languages", ["zh", "en"] if name in ("opensubtitlescom", "opensubtitles") else ["en"]),
            "enabled": name in enabled,
            "priority": priority.index(name) if name in priority else 999,
            "state": h.get("state", "OK"),
            "fail_count": h.get("fail_count", 0),
            "cooldown_until": h.get("cooldown_until"),
            "wait_until": h.get("wait_until"),
            # 回显有效配额（显式配置优先，否则默认表），与编排层限速、工厂行为一致。
            "rate_limit": (lambda rl: {
                "count": rl.count, "window_seconds": rl.window_seconds,
                "is_default": normalize_provider_name(name) not in explicit_limits,
            })(rate_limit_for(rate_limits, name)),
            "credential_configured": credential_configured,
            "credential_fields": cred_fields,
        })
    return {"items": items, "enabled": sorted(enabled)}


@router.get("/health")
def providers_health() -> dict:
    """字幕源健康状态入口。"""
    return {"items": _quota().all_health()}


class ProviderUpdate(BaseModel):
    enabled: bool | None = None
    priority: int | None = None
    # 配额：整数 N（60 秒窗口）或 {"count": N, "window_seconds": W}；None 表示不修改。
    # 用 Any 而非 int | dict：Pydantic 会把 true 强转成 1，绕过下方对 bool 的显式拦截。
    rate_limit: Any | None = None


@router.patch("/{name}")
def update_provider(name: str, payload: ProviderUpdate) -> dict:
    name = _canonical(name)
    store = get_config_store()
    enabled = [_canonical(n) for n in (store.get("providers.enabled") or [])]
    if payload.enabled is not None:
        if payload.enabled and name not in enabled:
            enabled.append(name)
        elif not payload.enabled and name in enabled:
            enabled.remove(name)
        # 回写规范化列表，顺带迁移历史别名（opensubtitles_com -> opensubtitlescom）。
        store.set("providers.enabled", list(dict.fromkeys(enabled)), operator="ui")
    if payload.priority is not None:
        priority = [_canonical(p) for p in (store.get("providers.priority") or [])]
        priority = [p for p in priority if p != name]
        priority.insert(max(0, min(payload.priority, len(priority))), name)
        store.set("providers.priority", list(dict.fromkeys(priority)), operator="ui")
    if payload.rate_limit is not None:
        raw = payload.rate_limit
        value: Any = raw
        if isinstance(raw, bool):
            raise HTTPException(status_code=400, detail="配额格式非法")
        if isinstance(raw, dict):
            count = raw.get("count", 0)
            window = raw.get("window_seconds", 60)
            if (isinstance(count, bool) or isinstance(window, bool)
                    or not isinstance(count, (int, float)) or not isinstance(window, (int, float))
                    or int(count) != count or int(window) != window
                    or count < 0 or window < 1):
                raise HTTPException(status_code=400, detail="配额格式非法：count 需 >=0，window_seconds 需 >=1")
            value = {"count": int(count), "window_seconds": int(window)}
        elif isinstance(raw, (int, float)):
            if int(raw) != raw or raw < 0:
                raise HTTPException(status_code=400, detail="配额上限不能为负数")
            value = int(raw)
        else:
            raise HTTPException(status_code=400, detail="配额格式非法")
        limits = dict(store.get("providers.rate_limit") or {})
        # 显式存 0 表示不限速；不能移除条目，否则 ASSRT 会被默认配额兜底回 20。
        limits[name] = value
        store.set("providers.rate_limit", limits, operator="ui")
    return {"ok": True, "name": name}


@router.post("/{name}/test")
def test_provider(name: str) -> dict:
    """对单个源做连接测试；手动测试不影响生产熔断计数。"""
    ok, message = probe_provider(name)
    return {"ok": ok, "message": message}


@router.get("/{name}/quota")
def provider_quota(name: str) -> dict:
    store = get_config_store()
    quota = _quota()
    provider = build_custom_provider(name, store, quota)
    remote = provider.quota_status() if provider else {}
    return {
        "provider": name,
        "local": quota.quota_status(name),
        "remote": remote,
    }


@router.post("/{name}/reset-health")
def reset_provider_health(name: str) -> dict:
    """手动解除熔断与配额等待（人工确认站点已恢复时用）。"""
    _quota().reset_health(name)
    return {"ok": True, "provider": name, "state": "OK", "wait_until": None}
