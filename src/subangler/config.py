"""配置中心：分层配置、加密存储、审计与即时生效。

设计要点（见设计方案 4.1）：
- 优先级：代码默认值 < app_config(数据库/页面) < 环境变量(仅首次引导)
- 敏感项用 Fernet 加密落库，页面只显示掩码
- 每次写入递增 config_version，Worker 在任务开始时读取最新版本
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Text,
    delete,
    func,
    select,
)
from sqlalchemy.orm import declarative_base, sessionmaker

from .core.db import make_engine

Base = declarative_base()

DEFAULT_SECRET_PATH = Path("config/secret.key")
DEFAULT_DB_PATH = Path("config/subangler.db")
MASK = "****"
SENSITIVE_HINT = ("key", "token", "password", "secret", "cookie", "credential")


class ConfigError(RuntimeError):
    """配置读写错误。"""


def _audit_summary(key: str, old: Any, new: Any) -> str:
    """把配置变更压成一句人话，避免审计页刷屏（如 priority 整条数组）。"""
    if old == MASK or new == MASK:
        return "敏感值已更新（内容不记录）"
    # 列表：展示新增/移除项，或「顺序调整」
    if isinstance(old, list) and isinstance(new, list):
        added = [x for x in new if x not in old]
        removed = [x for x in old if x not in new]
        parts = []
        if added:
            parts.append(f"新增 {', '.join(str(x) for x in added[:6])}")
        if removed:
            parts.append(f"移除 {', '.join(str(x) for x in removed[:6])}")
        if parts:
            return "；".join(parts) + ("…" if len(added) + len(removed) > 6 else "")
        if old != new:
            return f"顺序调整（{len(new)} 项）"
        return "无变化"
    # 标量/字典：截断显示
    def short(v: Any) -> str:
        s = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        return s if len(s) <= 60 else s[:57] + "…"
    if old is None:
        return f"设为 {short(new)}"
    return f"{short(old)} → {short(new)}"


class ConfigAudit(Base):
    __tablename__ = "config_audit"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String(128), nullable=False, index=True)
    old_value = Column(Text, nullable=True)
    new_value = Column(Text, nullable=True)
    operator = Column(String(128), nullable=False, default="system")
    changed_at = Column(DateTime, nullable=False, server_default=func.now())


class AppConfig(Base):
    __tablename__ = "app_config"

    key = Column(String(128), primary_key=True)
    value_json = Column(Text, nullable=False)
    value_type = Column(String(32), nullable=False, default="json")
    sensitive = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


@dataclass(frozen=True)
class ConfigEntry:
    key: str
    value_type: str
    sensitive: bool
    default: Any
    description: str = ""


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in SENSITIVE_HINT)


def normalize_flaresolverr_url(raw: str | None) -> str:
    """规范化 FlareSolverr 基址：去空白、结尾斜杠，并兼容误填的 /v1 后缀。

    页面填入 ``http://host:8191``、``http://host:8191/``、``http://host:8191/v1``
    或 ``http://host:8191/v1/`` 都会归一为 ``http://host:8191``，
    调用方自行拼 ``/v1``，避免 ``/v1/v1`` 或 ``//v1``。
    """
    url = (raw or "").strip().rstrip("/")
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


@dataclass(frozen=True)
class RateLimit:
    """某源的配额窗口：window_seconds 秒内最多 count 次；count <= 0 表示不限速。

    整数写法等价于 window_seconds=60（兼容旧配置与页面）。
    """

    count: int
    window_seconds: int = 60


# 各字幕源默认配额上限（请求/分钟），0 = 不限速；语义为 60 秒窗口。
# 新增字幕源时如需默认限速，在这里登记一行即可，UI 显示、工厂、编排层限速会自动生效。
# 目前只有 ASSRT 有官方配额数据（初始 20 次/分钟，token 与 IP 共享）；其他源默认不限速。
DEFAULT_RATE_LIMITS: dict[str, int] = {"assrt": 20}


def normalize_provider_name(name: str) -> str:
    """归一化 Provider 名：忽略大小写与 . / _ / - 等分隔符。

    UI 配置用的是规范名（如 opensubtitlescom），字幕实例显示名可能是
    "OpenSubtitles.com"，两者需匹配到同一个配额条目。
    """
    return re.sub(r"[._-]", "", (name or "").strip().lower())


def normalize_rate_limit_value(raw: Any) -> int | dict[str, int]:
    """严格校验并规范化单个源的配额值（路由写入与配置中心共用一套规则）。

    接受整数 N（60 秒窗口，0 = 不限速）或 {"count": N, "window_seconds": W}；
    不接受 bool、非整数数值、负数 count 或 <1 的窗口。非法值抛 ValueError。
    """
    if isinstance(raw, bool):
        raise ValueError("配额格式非法")
    if isinstance(raw, dict):
        count = raw.get("count", 0)
        window = raw.get("window_seconds", 60)
        if (isinstance(count, bool) or isinstance(window, bool)
                or not isinstance(count, (int, float)) or not isinstance(window, (int, float))
                or int(count) != count or int(window) != window
                or count < 0 or window < 1):
            raise ValueError("配额格式非法：count 需 >=0，window_seconds 需 >=1")
        return {"count": int(count), "window_seconds": int(window)}
    if isinstance(raw, (int, float)):
        if int(raw) != raw:
            raise ValueError("配额格式非法")
        if raw < 0:
            raise ValueError("配额上限不能为负数")
        return int(raw)
    raise ValueError("配额格式非法")


def _parse_rate_limit(value: Any) -> RateLimit:
    """把单个配额值解析为 RateLimit。

    支持两种写法：整数 N（60 秒窗口）或 {"count": N, "window_seconds": W}。
    对象缺 window_seconds 取 60；count <= 0 一律表示不限（RateLimit(0, 60)）。
    非法值（负数 count、负数窗口、非数字、非整数类型）抛 ValueError。
    """
    if isinstance(value, bool):
        raise ValueError("配额必须是整数或 {count, window_seconds} 对象")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("count 必须 >= 0")
        return RateLimit(value, 60)
    if isinstance(value, dict):
        raw_count = value.get("count", 0)
        raw_window = value.get("window_seconds", 60)
        if isinstance(raw_count, bool) or isinstance(raw_window, bool):
            raise ValueError("count / window_seconds 必须为整数")
        try:
            count = int(raw_count)
            window = int(raw_window)
        except (TypeError, ValueError) as exc:
            raise ValueError("count / window_seconds 必须为数字") from exc
        if count < 0:
            raise ValueError("count 必须 >= 0")
        if window < 1:
            raise ValueError("window_seconds 必须 >= 1")
        return RateLimit(count, window)
    raise ValueError("配额必须是整数或 {count, window_seconds} 对象")


def rate_limit_for(limits: dict | None, provider: str) -> RateLimit:
    """解析某源的有效配额：显式配置优先，否则用默认表，未登记则 0（不限速）。

    查找时对 key 做归一化匹配，兼容别名与大小写差异；显式 0 会被正确保留。
    返回 RateLimit(count, window_seconds)；整数写法等价于 60 秒窗口。
    非法值抛 ValueError。
    """
    limits = limits or {}
    key = normalize_provider_name(provider)
    for cfg_key, cfg_value in limits.items():
        if normalize_provider_name(str(cfg_key)) == key:
            return _parse_rate_limit(cfg_value)
    return _parse_rate_limit(DEFAULT_RATE_LIMITS.get(key, 0))


_VALID_LOG_LEVELS = {"critical", "error", "warning", "info", "debug", "trace"}


def current_log_level() -> str:
    """读取配置中的日志级别；非法值或配置异常时回落到 info。"""
    try:
        level = str(get_config_store().get("general.log_level") or "info").lower()
    except Exception:  # noqa: BLE001 - 启动引导阶段配置可能尚未就绪
        return "info"
    return level if level in _VALID_LOG_LEVELS else "info"


# 默认配置注册表：所有页面可配置项都在这里声明
DEFAULTS: dict[str, ConfigEntry] = {
    # 系统固定为单中文：不再提供「默认下载语言」「仅用中文」等语言选择项。
    "general.log_level": ConfigEntry("general.log_level", "str", False, "INFO", "日志级别"),
    # 媒体库的扫描配置已迁移到每个媒体库自身（media_library 表），不再作为全局项。
    "providers.enabled": ConfigEntry("providers.enabled", "json", False, ["opensubtitlescom", "subdl", "assrt"], "启用的字幕源"),
    "providers.priority": ConfigEntry("providers.priority", "json", False, [], "Provider 优先级（字幕源页面拖拽顺序）"),
    "providers.selection_mode": ConfigEntry("providers.selection_mode", "str", False, "score", "选片策略：score=评分优先（取最高分），order=排序优先（按字幕源顺序取首个达标候选）"),
    "providers.min_score": ConfigEntry("providers.min_score", "int", False, 60, "最低接受评分"),
    "providers.timeout_seconds": ConfigEntry("providers.timeout_seconds", "int", False, 20, "请求超时"),
    "providers.rate_limit": ConfigEntry("providers.rate_limit", "json", False, dict(DEFAULT_RATE_LIMITS), "各源限速默认表（ASSRT 20/分钟，未登记源 0 不限速）"),
    "providers.quota_wait_enabled": ConfigEntry("providers.quota_wait_enabled", "bool", False, True, "配额用尽时自动等待恢复（仅自建源）；关闭后直接记限流不可用"),
    "providers.quota_wait_max_seconds": ConfigEntry("providers.quota_wait_max_seconds", "int", False, 600, "单次原地等待上限（秒）"),
    "providers.quota_wait_max_retries": ConfigEntry("providers.quota_wait_max_retries", "int", False, 2, "同一部视频对同一个字幕源的等待次数上限"),
    "providers.endpoints": ConfigEntry("providers.endpoints", "json", False, {}, "站点 URL 覆盖"),
    "credentials.opensubtitles_api_key": ConfigEntry("credentials.opensubtitles_api_key", "str", True, "", "OpenSubtitles.com API Key"),
    "credentials.opensubtitles_username": ConfigEntry("credentials.opensubtitles_username", "str", True, "", "OpenSubtitles.com 用户名"),
    "credentials.opensubtitles_password": ConfigEntry("credentials.opensubtitles_password", "str", True, "", "OpenSubtitles.com 密码"),
    "credentials.assrt_token": ConfigEntry("credentials.assrt_token", "str", True, "", "ASSRT token"),
    "credentials.subdl_api_key": ConfigEntry("credentials.subdl_api_key", "str", True, "", "SubDL API Key"),
    "credentials.zimuku_cookies": ConfigEntry("credentials.zimuku_cookies", "str", True, "", "Zimuku cookies"),
    "providers.assrt_base_url": ConfigEntry("providers.assrt_base_url", "str", False, "https://api.assrt.net", "ASSRT API 地址"),
    "providers.subdl_base_url": ConfigEntry("providers.subdl_base_url", "str", False, "https://api.subdl.com", "SubDL API 地址"),
    "providers.zimuku_base_url": ConfigEntry("providers.zimuku_base_url", "str", False, "https://zimuku.org", "Zimuku 站点地址（域名漂移时可改）"),
    "providers.flaresolverr_url": ConfigEntry("providers.flaresolverr_url", "str", False, "", "FlareSolverr 地址（可选，应对 JS 挑战）"),
    "output.skip_existing": ConfigEntry("output.skip_existing", "bool", False, True, "已有字幕则跳过"),
    "library.auto_download_after_scan": ConfigEntry("library.auto_download_after_scan", "bool", False, True, "扫描成功后自动为新增且缺字幕的视频创建下载任务"),
    "compat.csuf_enabled": ConfigEntry("compat.csuf_enabled", "bool", False, False,
        "启用 ChineseSubFinder 兼容接口（供 NAS-TOOLS 2.9.1 调用）"),
    "compat.csuf_api_key": ConfigEntry("compat.csuf_api_key", "str", True, "",
        "兼容接口的 Bearer API Key（设置页生成）"),
    "compat.csuf_path_map": ConfigEntry("compat.csuf_path_map", "json", False, [],
        "兼容接口路径前缀映射 [{\"from\": \"NAS-TOOLS 传入前缀\", \"to\": \"本机前缀\"}]"),
    "security.session_hours": ConfigEntry("security.session_hours", "int", False, 168, "会话有效期（小时）"),
    "security.admin_username": ConfigEntry("security.admin_username", "str", False, "admin", "管理员用户名（首次引导）"),
    "security.admin_password": ConfigEntry("security.admin_password", "str", True, "", "管理员密码（首次引导，加密存储）"),
}


class ConfigStore:
    """配置中心。线程安全，Fernet 加密敏感项，写操作留审计。"""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH, secret_path: Path | str = DEFAULT_SECRET_PATH):
        self.db_path = Path(db_path)
        self.secret_path = Path(secret_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._version = 0

        self._engine = make_engine(self.db_path)
        self._Session = sessionmaker(bind=self._engine, expire_on_commit=False)
        Base.metadata.create_all(self._engine)

        self._fernet = self._load_or_create_fernet()
        self._bootstrap_defaults()
        self._bootstrap_env()
        with self._Session() as session:
            self._version = int(session.execute(select(func.count()).select_from(AppConfig)).scalar_one())

    # ---------- 加密 ----------
    def _load_or_create_fernet(self) -> Fernet:
        if self.secret_path.exists():
            raw = self.secret_path.read_bytes().strip()
            if not raw:
                raise ConfigError(f"密钥文件为空: {self.secret_path}")
        else:
            raw = Fernet.generate_key()
            self.secret_path.parent.mkdir(parents=True, exist_ok=True)
            self.secret_path.write_bytes(raw)
            try:
                os.chmod(self.secret_path, 0o600)
            except OSError:
                pass  # Windows 不支持 POSIX 权限，忽略
        try:
            return Fernet(raw)
        except ValueError as exc:
            raise ConfigError(f"无效的加密密钥: {self.secret_path}") from exc

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            raise ConfigError("凭证解密失败，密钥可能已更换") from exc

    # ---------- 引导 ----------
    # 已废弃配置项：升级时从库中清除，避免旧值继续影响逻辑。
    _RETIRED_KEYS = (
        "general.languages",
        "general.chinese_only",
        "output.merge_bilingual",
        "providers.language_order",  # 旧语言路由已被 enabled + priority 取代
        "general.search_mode",
        "general.download_concurrency",
        "security.allow_registration",
        "notify.webhook_url",
        "output.naming",
    )

    def _bootstrap_defaults(self) -> None:
        with self._Session() as session:
            for entry in DEFAULTS.values():
                exists = session.get(AppConfig, entry.key)
                if exists:
                    continue
                value = self._coerce(entry.default, entry.value_type)
                session.add(
                    AppConfig(
                        key=entry.key,
                        value_json=json.dumps(value, ensure_ascii=False),
                        value_type=entry.value_type,
                        sensitive=entry.sensitive,
                    )
                )
            # 清理历史遗留的多语言配置行（幂等，重复启动无害）。
            session.execute(delete(AppConfig).where(AppConfig.key.in_(self._RETIRED_KEYS)))
            # 旧库升级：空的限速字典补上 ASSRT 官方默认配额；用户显式设置（含 0=不限速）不覆盖。
            rate_row = session.get(AppConfig, "providers.rate_limit")
            if rate_row is not None:
                try:
                    rate_value = json.loads(rate_row.value_json or "{}")
                except (ValueError, TypeError):
                    rate_value = {}
                if isinstance(rate_value, dict) and not rate_value:
                    rate_row.value_json = json.dumps(DEFAULT_RATE_LIMITS, ensure_ascii=False)
            session.commit()

    def _bootstrap_env(self) -> None:
        """环境变量仅用于首次引导：仅在数据库值为空时写入。"""
        mapping = {
            "ADMIN_USERNAME": "security.admin_username",
            "ADMIN_PASSWORD": "security.admin_password",
            "SUBANGLER_LOG_LEVEL": "general.log_level",
        }
        with self._Session() as session:
            changed = False
            for env_key, cfg_key in mapping.items():
                env_value = os.environ.get(env_key)
                if not env_value:
                    continue
                row = session.get(AppConfig, cfg_key)
                if row is None:
                    # _bootstrap_defaults() 已为所有 DEFAULTS 键建行；映射键缺失说明数据损坏。
                    raise ConfigError(f"配置主键缺失: {cfg_key}")
                current = json.loads(row.value_json or '""')
                if current not in (None, "", [], {}):
                    continue
                raw = self.encrypt(env_value) if row.sensitive else env_value
                row.value_json = json.dumps(raw, ensure_ascii=False)
                changed = True
            if changed:
                session.commit()

    # ---------- 值转换与掩码 ----------
    @staticmethod
    def _coerce(value: Any, value_type: str) -> Any:
        if value_type == "int":
            return int(value)
        if value_type == "bool":
            return bool(value)
        if value_type == "str":
            return str(value)
        if value_type == "json":
            return value
        raise ConfigError(f"未知配置类型: {value_type}")

    @staticmethod
    def _validate(key: str, coerced: Any) -> None:
        """写入校验：目前只约束有结构要求的配额表，避免非法值让下游 500。"""
        if key != "providers.rate_limit":
            return
        if not isinstance(coerced, dict):
            raise ConfigError("providers.rate_limit 必须是 {字幕源: 配额} 对象")
        for name, value in coerced.items():
            try:
                _parse_rate_limit(value)
            except ValueError as exc:
                raise ConfigError(f"字幕源 {name} 的配额非法: {exc}") from exc

    def mask(self, key: str, value: Any) -> Any:
        entry = DEFAULTS.get(key)
        sensitive = entry.sensitive if entry else _is_sensitive(key)
        if not sensitive or value in (None, "", [], {}):
            return value
        text = str(value)
        if len(text) <= 4:
            return MASK
        return f"{text[:3]}{MASK}{text[-2:]}"

    # ---------- 读 ----------
    @property
    def version(self) -> int:
        return self._version

    def get(self, key: str, *, decrypted: bool = False) -> Any:
        entry = DEFAULTS.get(key)
        if entry is None:
            raise ConfigError(f"未知配置项: {key}")
        with self._Session() as session:
            row = session.get(AppConfig, key)
        if row is None:
            return entry.default
        raw = json.loads(row.value_json)
        if row.sensitive and decrypted and isinstance(raw, str) and raw:
            return self.decrypt(raw)
        if row.sensitive and not decrypted:
            return self.mask(key, raw)
        return self._coerce(raw, row.value_type)

    def get_secret(self, key: str) -> str:
        """供内部模块取明文凭证；页面永远走 get()（掩码）。"""
        value = self.get(key, decrypted=True)
        return str(value) if value is not None else ""

    def all(self, *, decrypted: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, entry in DEFAULTS.items():
            result[key] = self.get(key, decrypted=decrypted)
        return result

    # ---------- 写 ----------
    def set(self, key: str, value: Any, *, operator: str = "system", encrypt: bool | None = None) -> None:
        entry = DEFAULTS.get(key)
        if entry is None:
            raise ConfigError(f"未知配置项: {key}")
        sensitive = entry.sensitive if encrypt is None else encrypt
        coerced = self._coerce(value, entry.value_type)
        self._validate(key, coerced)
        stored = self.encrypt(str(coerced)) if sensitive and coerced not in (None, "") else coerced
        stored_json = json.dumps(stored, ensure_ascii=False)

        with self._lock, self._Session() as session:
            row = session.get(AppConfig, key)
            old_raw = json.loads(row.value_json) if row else None
            old_display = MASK if sensitive and old_raw else old_raw
            new_display = MASK if sensitive and coerced else coerced

            if row is None:
                row = AppConfig(key=key, value_json=stored_json, value_type=entry.value_type, sensitive=sensitive)
                session.add(row)
            else:
                row.value_json = stored_json
                row.value_type = entry.value_type
                row.sensitive = sensitive

            session.add(
                ConfigAudit(
                    key=key,
                    old_value=json.dumps(old_display, ensure_ascii=False) if old_display is not None else None,
                    new_value=json.dumps(new_display, ensure_ascii=False) if new_display is not None else None,
                    operator=operator,
                )
            )
            session.commit()
            self._version += 1

    def update_many(self, values: dict[str, Any], *, operator: str = "system") -> list[str]:
        """批量更新，返回实际发生变化的 key。"""
        changed: list[str] = []
        for key, value in values.items():
            if key not in DEFAULTS:
                raise ConfigError(f"未知配置项: {key}")
            current = self.get(key, decrypted=False)
            if current != value:
                self.set(key, value, operator=operator)
                changed.append(key)
        return changed

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._Session() as session:
            rows = session.execute(
                select(ConfigAudit).order_by(ConfigAudit.changed_at.desc()).limit(limit)
            ).scalars().all()
        result = []
        for r in rows:
            old = json.loads(r.old_value) if r.old_value else None
            new = json.loads(r.new_value) if r.new_value else None
            result.append({
                "key": r.key,
                "old_value": old,
                "new_value": new,
                "summary": _audit_summary(r.key, old, new),
                "operator": r.operator,
                "changed_at": r.changed_at.isoformat() + "Z" if r.changed_at else None,
            })
        return result

    def export(self, *, decrypted: bool = False) -> dict[str, Any]:
        return {key: self.get(key, decrypted=decrypted) for key in DEFAULTS}

    def import_config(self, values: dict[str, Any], *, operator: str = "system") -> int:
        """导入不覆盖已有非空凭证，避免误清空。"""
        count = 0
        for key, value in values.items():
            if key not in DEFAULTS:
                continue
            entry = DEFAULTS[key]
            if entry.sensitive and self.get(key, decrypted=True) not in (None, ""):
                continue
            self.set(key, value, operator=operator)
            count += 1
        return count


_store: ConfigStore | None = None
_store_lock = threading.Lock()


def get_config_store() -> ConfigStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                db_path = Path(os.environ.get("SUBANGLER_DB_PATH", str(DEFAULT_DB_PATH)))
                secret_path = db_path.parent / "secret.key"
                _store = ConfigStore(db_path=db_path, secret_path=secret_path)
    return _store


def reset_config_store() -> None:
    """仅供测试使用。"""
    global _store
    with _store_lock:
        _store = None
