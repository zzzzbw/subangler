"""视频列表 API：分页、模糊搜索、状态筛选。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from subangler.auth import AuthManager, init_auth_from_config, set_auth_manager
from subangler.config import ConfigStore, reset_config_store
from subangler.core.models import MediaLibrary, Subtitle, Video
from subangler.main import app
from subangler.worker.tasks import TaskContext


@pytest.fixture
def client_and_ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-123")
    db = tmp_path / "app.db"
    store = ConfigStore(db_path=db, secret_path=tmp_path / "secret.key")
    ctx = TaskContext(db_path=str(db), config_store=store)
    monkeypatch.setenv("SUBANGLER_DB_PATH", str(db))
    reset_config_store()
    auth_db = str(tmp_path / "auth.db")
    set_auth_manager(AuthManager(db_path=auth_db))
    init_auth_from_config(db_path=auth_db)

    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media", name="TV")
        session.add(lib)
        session.flush()
        videos = [
            Video(library_id=lib.id, path="/media/ShowA/S01E01.mkv", title="Fallout", status="has_subtitle"),
            Video(library_id=lib.id, path="/media/ShowA/S01E02.mkv", title="Fallout", status="scanned"),
            Video(library_id=lib.id, path="/media/ShowB/S02E01.mkv", title="Breaking Bad", status="needs_attention"),
            Video(library_id=lib.id, path="/media/ShowB/S02E02.mkv", title="Breaking Bad", status="scanned"),
            Video(library_id=lib.id, path="/media/Movie.2024.mp4", title="The Matrix", status="scanned"),
            # 中文样本：一条内嵌中文、一条外挂中文，用于「缺失中文」筛选
            Video(library_id=lib.id, path="/media/EmbeddedZH.mkv", title="EmbeddedZH",
                  status="embedded_subtitle", embedded_langs="en,zh"),
            Video(library_id=lib.id, path="/media/ExternalZH.mkv", title="ExternalZH",
                  status="has_subtitle", embedded_langs="en"),
        ]
        session.add_all(videos)
        session.flush()
        session.add(Subtitle(video_id=videos[-1].id, language="zh-CN", path="/media/ExternalZH.zh.srt"))
        session.commit()

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={
            "username": "admin", "password": "test-pass-123",
        }).status_code == 200
        yield client


def test_pagination_returns_real_total(client_and_ctx):
    client = client_and_ctx
    r = client.get("/api/videos?page=1&page_size=2")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 7
    assert data["pages"] == 4
    assert data["page"] == 1 and data["page_size"] == 2
    assert len(data["items"]) == 2
    assert [v["id"] for v in data["items"]] == [1, 2]

    r2 = client.get("/api/videos?page=4&page_size=2").json()
    assert len(r2["items"]) == 1
    assert r2["items"][0]["id"] == 7


def test_fuzzy_search_on_title_and_path(client_and_ctx):
    client = client_and_ctx
    # 标题模糊匹配（大小写不敏感）
    r = client.get("/api/videos?q=fall").json()
    assert r["total"] == 2
    assert all("Fallout" == v["title"] for v in r["items"])
    # 路径模糊匹配
    r = client.get("/api/videos?q=showb").json()
    assert r["total"] == 2
    # 无命中
    r = client.get("/api/videos?q=not-exist").json()
    assert r["total"] == 0 and r["items"] == []


def test_status_groups_and_combined_filters(client_and_ctx):
    client = client_and_ctx
    # 真实四状态：字幕异常仅 needs_attention
    assert client.get("/api/videos?status=needs_attention").json()["total"] == 1
    # 已有字幕组 = has_subtitle(2) + embedded_subtitle(1)
    assert client.get("/api/videos?status=has_subtitle").json()["total"] == 3
    # 具体状态仍可精确筛选：scanned(3) = ShowA S01E02 + ShowB S02E02 + Movie
    assert client.get("/api/videos?status=scanned").json()["total"] == 3
    # 状态 + 搜索 + 分页组合
    r = client.get("/api/videos?status=scanned&q=showb&page=1&page_size=1").json()
    assert r["total"] == 1
    assert r["pages"] == 1
    assert len(r["items"]) == 1


def test_missing_chinese_filter(client_and_ctx):
    client = client_and_ctx
    # 内嵌中文（embedded_langs=en,zh）与外挂中文（zh-CN）都应被排除
    r = client.get("/api/videos?status=missing_zh").json()
    assert r["total"] == 5
    paths = [v["path"] for v in r["items"]]
    assert "/media/EmbeddedZH.mkv" not in paths
    assert "/media/ExternalZH.mkv" not in paths


def test_page_size_param(client_and_ctx):
    client = client_and_ctx
    r = client.get("/api/videos?page_size=2").json()
    assert r["total"] == 7
    assert r["page_size"] == 2
    assert len(r["items"]) == 2




def test_missing_video_stats_filter_and_download_rejection(tmp_path, monkeypatch):
    """S07：失联视频的统计口径、筛选、排除与下载拒绝。"""
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-123")
    db = tmp_path / "missing.db"
    store = ConfigStore(db_path=db, secret_path=tmp_path / "secret.key")
    ctx = TaskContext(db_path=str(db), config_store=store)
    monkeypatch.setenv("SUBANGLER_DB_PATH", str(db))
    reset_config_store()
    auth_db = str(tmp_path / "auth.db")
    set_auth_manager(AuthManager(db_path=auth_db))
    init_auth_from_config(db_path=auth_db)
    with ctx.SessionLocal() as s:
        lib = MediaLibrary(root_path="/media", name="TV")
        s.add(lib); s.flush()
        s.add(Video(library_id=lib.id, path="/media/missing.mkv", status="missing"))
        s.add(Video(library_id=lib.id, path="/media/ok.mkv", status="scanned"))
        s.commit()
    from subangler.main import app
    with TestClient(app) as c:
        assert c.post("/api/auth/login", json={
            "username": "admin", "password": "test-pass-123"
        }).status_code == 200
        stats = c.get("/api/videos/stats").json()
        assert stats["total"] == 2 and stats["missing_files"] == 1
        assert stats["missing_zh"] == 1 and stats["scanned"] == 1
        assert c.get("/api/videos?status=missing").json()["total"] == 1
        assert c.get("/api/videos?status=missing_zh").json()["total"] == 1
        miss_id = c.get("/api/videos?status=missing").json()["items"][0]["id"]
        resp = c.post("/api/jobs/download", json={"video_ids": [miss_id]})
        assert resp.status_code == 400 and str(miss_id) in resp.json()["detail"]
        assert all(i["id"] != miss_id for i in c.get("/api/videos/options").json()["items"])
    ctx.close()
