"""配置中心测试：默认值、加密、掩码、审计、导入导出。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from subangler.config import (
    DEFAULT_RATE_LIMITS,
    DEFAULTS,
    ConfigError,
    ConfigStore,
    RateLimit,
    normalize_provider_name,
    rate_limit_for,
)


@pytest.fixture
def store(tmp_path):
    return ConfigStore(db_path=tmp_path / "test.db", secret_path=tmp_path / "secret.key")


def test_fernet_key_created_and_reused(tmp_path):
    secret = tmp_path / "secret.key"
    db = tmp_path / "a.db"
    s1 = ConfigStore(db_path=db, secret_path=secret)
    key1 = secret.read_bytes()
    s1.set("credentials.assrt_token", "token-12345")
    # 用同一密钥文件重新打开同一数据库，仍可解密
    s2 = ConfigStore(db_path=db, secret_path=secret)
    assert secret.read_bytes() == key1
    assert s2.get_secret("credentials.assrt_token") == "token-12345"


def test_default_values(store):
    # 系统固定为单中文，不再有多语言/仅用中文/双语合并等配置项。
    for retired in (
        "general.languages", "general.chinese_only", "output.merge_bilingual",
        "providers.language_order",
        "general.search_mode", "general.download_concurrency",
        "security.allow_registration", "notify.webhook_url", "output.naming",
    ):
        with pytest.raises(ConfigError):
            store.get(retired)
    assert store.get("providers.min_score") == 60
    assert store.get("providers.selection_mode") == "score"
    assert store.get("providers.rate_limit") == {"assrt": 20}
    assert store.get("output.skip_existing") is True
    assert store.get("library.auto_download_after_scan") is True


def test_rate_limit_old_empty_dict_migrates_to_default(tmp_path):
    """旧库升级：空限速字典补 ASSRT 默认 20；显式值（含 0）不被覆盖。"""
    db = tmp_path / "old.db"
    secret = tmp_path / "secret.key"
    s = ConfigStore(db_path=db, secret_path=secret)
    # 模拟旧库：限速为空字典
    s.set("providers.rate_limit", {}, operator="test")
    s2 = ConfigStore(db_path=db, secret_path=secret)
    assert s2.get("providers.rate_limit") == {"assrt": 20}
    # 显式设 0（不限速）后重启不应被默认值覆盖
    s2.set("providers.rate_limit", {"assrt": 0}, operator="test")
    s3 = ConfigStore(db_path=db, secret_path=secret)
    assert s3.get("providers.rate_limit") == {"assrt": 0}


def test_language_order_row_removed_on_upgrade(tmp_path):
    """旧库中的 providers.language_order 会在启动时清除，不再影响字幕源路由。"""
    db = tmp_path / "legacy.db"
    secret = tmp_path / "secret.key"
    ConfigStore(db_path=db, secret_path=secret)  # 建表
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO app_config (key, value_json, value_type, sensitive) VALUES (?, ?, ?, ?)",
            ("providers.language_order", '{"zh":["assrt","zimuku","opensubtitles"]}', "json", 0),
        )
    ConfigStore(db_path=db, secret_path=secret)  # 升级时清理
    with sqlite3.connect(db) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM app_config WHERE key = 'providers.language_order'"
        ).fetchone()[0]
    assert count == 0


def test_unused_config_rows_removed_on_upgrade(tmp_path):
    """旧库里无对应功能的配置项会在启动时清除。"""
    db = tmp_path / "legacy.db"
    secret = tmp_path / "secret.key"
    ConfigStore(db_path=db, secret_path=secret)
    keys = (
        "general.search_mode", "general.download_concurrency",
        "security.allow_registration", "notify.webhook_url", "output.naming",
    )
    with sqlite3.connect(db) as conn:
        for key in keys:
            conn.execute(
                "INSERT INTO app_config (key, value_json, value_type, sensitive) VALUES (?, ?, ?, ?)",
                (key, '"legacy"', "str", 0),
            )
    ConfigStore(db_path=db, secret_path=secret)
    with sqlite3.connect(db) as conn:
        count = conn.execute(
            f"SELECT COUNT(*) FROM app_config WHERE key IN ({','.join('?' for _ in keys)})", keys
        ).fetchone()[0]
    assert count == 0


def test_rate_limit_default_table_covers_all_providers():
    """默认配额表：ASSRT 有官方默认 20 次/60 秒；其余（含未来新增源）统一默认 0（不限速）。"""
    assert rate_limit_for({}, "assrt") == RateLimit(20, 60)
    assert rate_limit_for({}, "subdl") == RateLimit(0, 60)  # 未登记源默认 0，对 brand_new_provider 等同样成立
    assert DEFAULT_RATE_LIMITS == {"assrt": 20}


def test_rate_limit_lookup_normalizes_provider_name():
    """配额查找归一化：UI 规范名与字幕实例显示名（大小写/分隔符差异）能匹配。"""
    # 显示名 "OpenSubtitles.com" / "opensubtitles-com" 都能命中 UI 存的 opensubtitlescom
    limits = {"opensubtitlescom": 7}
    assert normalize_provider_name("OpenSubtitles.com") == normalize_provider_name("opensubtitlescom")
    assert rate_limit_for(limits, "OpenSubtitles.com") == RateLimit(7, 60)
    assert rate_limit_for(limits, "opensubtitles-com") == RateLimit(7, 60)
    # 显式 0 不被默认表覆盖
    assert rate_limit_for({"assrt": 0}, "assrt") == RateLimit(0, 60)


def test_secret_encrypted_at_rest_and_masked(store):
    store.set("credentials.assrt_token", "supersecret-token-abcdef")
    raw = store.get("credentials.assrt_token")
    assert "supersecret" not in str(raw)
    assert "****" in str(raw)
    assert store.get_secret("credentials.assrt_token") == "supersecret-token-abcdef"

    with store._Session() as session:
        row = session.execute(
            __import__("sqlalchemy").select(__import__("subangler.config", fromlist=["AppConfig"]).AppConfig)
        ).all()
    blobs = " ".join(str(r[0].value_json) for r in row)
    assert "supersecret-token-abcdef" not in blobs


def test_audit_does_not_leak_secret(store):
    store.set("credentials.assrt_token", "very-secret-value")
    log = store.audit_log()
    entry = next(item for item in log if item["key"] == "credentials.assrt_token")
    assert "very-secret-value" not in json.dumps(entry, ensure_ascii=False)
    assert entry["new_value"] == "****"


def test_update_many_and_version(store):
    v0 = store.version
    changed = store.update_many({"providers.min_score": 75, "general.log_level": "DEBUG"})
    assert set(changed) == {"providers.min_score", "general.log_level"}
    assert store.version == v0 + 2
    assert store.get("providers.min_score") == 75


def test_import_does_not_overwrite_existing_secret(store):
    store.set("credentials.assrt_token", "original-token")
    store.import_config({"credentials.assrt_token": "new-token", "general.log_level": "WARNING"})
    assert store.get_secret("credentials.assrt_token") == "original-token"
    assert store.get("general.log_level") == "WARNING"


def test_unknown_key_raises(store):
    with pytest.raises(ConfigError):
        store.get("does.not.exist")
    with pytest.raises(ConfigError):
        store.set("does.not.exist", "x")


def test_rate_limit_object_form_and_alias():
    """对象写法 {count, window_seconds} 生效，别名大小写/分隔符仍能命中。"""
    limits = {"OpenSubtitles.com": {"count": 3, "window_seconds": 3600}}
    assert rate_limit_for(limits, "opensubtitles-com") == RateLimit(3, 3600)
    assert rate_limit_for({"assrt": {"count": 5, "window_seconds": 900}}, "ASSRT") == RateLimit(5, 900)
    # 对象缺 window_seconds 时按 60 秒处理
    assert rate_limit_for({"subdl": {"count": 4}}, "subdl") == RateLimit(4, 60)


@pytest.mark.parametrize("bad", [-1, {"count": -1}, {"count": 2, "window_seconds": 0},
                                {"count": 2, "window_seconds": -5}, True, "3"])
def test_rate_limit_invalid_values_raise(bad):
    """非法配额值抛 ValueError，调用方据此给用户报 400，不静默按不限速处理。"""
    with pytest.raises(ValueError):
        rate_limit_for({"subdl": bad}, "subdl")


def test_quota_wait_config_defaults():
    """三个配额等待配置键的默认值与类型（设置页按普通 bool/int 字段渲染）。"""
    assert DEFAULTS["providers.quota_wait_enabled"].value_type == "bool"
    assert DEFAULTS["providers.quota_wait_enabled"].default is True
    assert DEFAULTS["providers.quota_wait_max_seconds"].value_type == "int"
    assert DEFAULTS["providers.quota_wait_max_seconds"].default == 600
    assert DEFAULTS["providers.quota_wait_max_retries"].value_type == "int"
    assert DEFAULTS["providers.quota_wait_max_retries"].default == 2


def test_set_rejects_invalid_rate_limit(store):
    """ConfigStore.set 直接写入非法配额时也抛 ConfigError（不依赖路由校验）。"""
    before = store.get("providers.rate_limit")
    with pytest.raises(ConfigError, match="字幕源 subdl 的配额非法"):
        store.set("providers.rate_limit", {"subdl": -1})
    assert store.get("providers.rate_limit") == before
    with pytest.raises(ConfigError, match="必须是"):
        store.set("providers.rate_limit", [1, 2, 3])
