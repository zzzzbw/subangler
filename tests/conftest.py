"""测试公共 fixture：TestClient 生命周期与配置库隔离。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from subangler.auth import AuthManager, init_auth_from_config, set_auth_manager
from subangler.config import reset_config_store
from subangler.main import app


@pytest.fixture
def client():
    """启动 lifespan 的 TestClient；app.state.ctx 在退出时正确释放。"""
    with TestClient(app) as c:
        yield c


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """重置配置与鉴权到隔离的临时库，避免测试间互相污染。"""
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-password-123")
    monkeypatch.setenv("SUBANGLER_DB_PATH", str(tmp_path / "app.db"))
    reset_config_store()
    set_auth_manager(AuthManager(db_path=str(tmp_path / "auth.db")))
    init_auth_from_config(db_path=str(tmp_path / "auth.db"))
    yield
    reset_config_store()
