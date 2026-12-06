"""API 验收：未登录被拒、登录后可读配置、health 免登录。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from subangler.main import app


@pytest.fixture(autouse=True)
def _isolated_api_env(isolated_env):
    """本模块所有用例复用 conftest 的隔离环境。"""
    yield


def test_test_flaresolverr_requires_login(client):
    assert client.post("/api/config/test-flaresolverr", json={"url": "http://x:8191"}).status_code == 401


def test_test_flaresolverr_returns_probe_result(client, monkeypatch):
    import subangler.api.routes.config as cfg_routes

    monkeypatch.setattr(cfg_routes, "probe_flaresolverr", lambda url, timeout=8: (True, "可用 http://x:8191 v3.5.2"))
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    resp = client.post("/api/config/test-flaresolverr", json={"url": "http://x:8191/"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "detail": "可用 http://x:8191 v3.5.2"}


def test_health_is_public(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert "checks" in resp.json()


def test_health_full_requires_login(client):
    assert client.get("/api/health/full").status_code == 401


def test_health_probe_true_requires_login(client):
    assert client.get("/api/health", params={"probe_providers": "true"}).status_code == 401


def test_health_probe_1_requires_login(client):
    assert client.get("/api/health", params={"probe_providers": "1"}).status_code == 401


def test_health_full_after_login(client, monkeypatch):
    import subangler.api.routes.health as health_routes

    report = SimpleNamespace(to_dict=lambda: {"ok": True, "checks": []})
    monkeypatch.setattr(health_routes, "run_doctor", lambda **kwargs: report)
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    resp = client.get("/api/health/full")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_config_requires_login(client):
    assert client.get("/api/config").status_code == 401
    assert client.patch("/api/config", json={"values": {}}).status_code == 401


def test_settings_hidden_keys_not_in_list(client):
    """设置页双入口键不在 /api/config 列表展示，但导出仍完整（备份迁移用）。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    keys = {item["key"] for item in client.get("/api/config").json()["items"]}
    for hidden in ("providers.enabled", "providers.priority", "security.admin_password"):
        assert hidden not in keys
    # 其它配置仍正常展示
    assert "providers.min_score" in keys
    assert "credentials.assrt_token" in keys
    # 导出包含全部键
    exported = client.get("/api/config/export").json()
    for hidden in ("providers.enabled", "providers.priority", "security.admin_password"):
        assert hidden in exported


def test_login_then_read_and_update_config(client):
    resp = client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    assert resp.status_code == 200
    assert "subangler_session" in resp.cookies

    resp = client.get("/api/config")
    assert resp.status_code == 200
    items = {item["key"]: item for item in resp.json()["items"]}
    # 掩码规则：敏感项有值时必须以 **** 展示（不能下发明文）；未配置时为空且未掩码。
    token = items["credentials.assrt_token"]
    if token["masked"]:
        assert "****" in str(token["value"])
    else:
        assert token["value"] in ("", None)

    resp = client.patch("/api/config", json={"values": {"providers.min_score": 70}})
    assert resp.status_code == 200
    assert "providers.min_score" in resp.json()["changed"]

    resp = client.get("/api/config")
    assert next(i for i in resp.json()["items"] if i["key"] == "providers.min_score")["value"] == 70


def test_secret_masked_via_api(client):
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    client.patch("/api/config", json={"values": {"credentials.assrt_token": "secret-token-xyz"}})
    resp = client.get("/api/config")
    item = next(i for i in resp.json()["items"] if i["key"] == "credentials.assrt_token")
    assert "secret-token-xyz" not in str(item["value"])
    assert item["masked"] is True


def test_reveal_secret_requires_login(client):
    resp = client.post("/api/config/reveal", json={"key": "credentials.assrt_token"})
    assert resp.status_code == 401


def test_reveal_secret_returns_plaintext(client):
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    client.patch("/api/config", json={"values": {"credentials.assrt_token": "secret-token-xyz"}})

    resp = client.post("/api/config/reveal", json={"key": "credentials.assrt_token"})
    assert resp.status_code == 200
    assert resp.json()["value"] == "secret-token-xyz"
    assert resp.json()["configured"] is True

    resp = client.post("/api/config/reveal", json={"key": "providers.min_score"})
    assert resp.status_code == 400


def test_test_connection_uses_shared_probe(client, monkeypatch):
    """设置页测试入口与字幕源页、系统自检共用 probe_provider。"""
    from subangler.providers.custom.assrt import AssrtProvider

    captured = {}

    def fake_check(self):
        captured["token"] = self.token
        return True, "连接正常，剩余配额 20"

    monkeypatch.setattr(AssrtProvider, "check_connection", fake_check)
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    client.patch("/api/config", json={"values": {"credentials.assrt_token": "saved-token-abc"}})

    resp = client.post("/api/config/test-connection", json={"provider": "assrt"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert "配额" in resp.json()["detail"]
    assert captured["token"] == "saved-token-abc"


def test_test_connection_without_credential_returns_failure(client):
    """缺少凭证时明确返回失败说明，不发起空凭证请求。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    resp = client.post("/api/config/test-connection", json={"provider": "assrt"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert "未配置凭证" in resp.json()["detail"]


def test_library_crud_with_per_library_scan_config(client):
    """每库独立保存 scan_cron / scan_depth / exclude_patterns / enabled。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})

    resp = client.post("/api/libraries", json={
        "root_path": "/media/config-lib", "name": "测试库",
        "scan_cron": "0 5 * * *", "scan_depth": 2,
        "exclude_patterns": ["*sample*", "*.nfo"],
    })
    assert resp.status_code == 201
    body = resp.json()
    assert body["scan_cron"] == "0 5 * * *"
    assert body["scan_depth"] == 2
    assert body["exclude_patterns"] == ["*sample*", "*.nfo"]
    lib_id = body["id"]

    resp = client.get("/api/libraries")
    item = next(x for x in resp.json()["items"] if x["id"] == lib_id)
    assert item["scan_depth"] == 2
    assert item["exclude_patterns"] == ["*sample*", "*.nfo"]

    resp = client.patch(f"/api/libraries/{lib_id}", json={
        "scan_cron": "30 6 * * *", "scan_depth": 4,
        "exclude_patterns": ["*/@eaDir/*"], "enabled": False,
    })
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["scan_cron"] == "30 6 * * *"
    assert updated["scan_depth"] == 4
    assert updated["exclude_patterns"] == ["*/@eaDir/*"]
    assert updated["enabled"] is False

    # 局部更新不覆盖其他字段
    resp = client.patch(f"/api/libraries/{lib_id}", json={"name": "改名"})
    assert resp.json()["scan_depth"] == 4
    assert resp.json()["name"] == "改名"

    assert client.patch("/api/libraries/999999", json={"name": "x"}).status_code == 404


def test_browse_directories_lists_subdirs_only(client, tmp_path):
    """目录浏览接口只返回子目录，支持返回父路径。"""
    import os
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})

    root = tmp_path / "media"
    (root / "欧美剧").mkdir(parents=True)
    (root / "电影").mkdir()
    (root / "poster.jpg").touch()

    resp = client.get("/api/libraries/browse", params={"path": str(root)})
    assert resp.status_code == 200
    body = resp.json()
    assert {d["name"] for d in body["dirs"]} == {"欧美剧", "电影"}
    assert all("poster.jpg" not in d["path"] for d in body["dirs"])
    assert body["current"] == str(root)
    assert body["parent"] == str(tmp_path)
    assert body["root"] is False

    resp = client.get("/api/libraries/browse", params={"path": str(root / "欧美剧")})
    assert resp.json()["parent"] == str(root)


def test_browse_directories_root_and_errors(client, tmp_path):
    """空路径返回根目录；不存在/非目录路径返回 400 可读错误。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})

    resp = client.get("/api/libraries/browse", params={"path": ""})
    assert resp.status_code == 200
    body = resp.json()
    assert body["root"] is True
    assert body["parent"] is None
    assert len(body["dirs"]) >= 1

    resp = client.get("/api/libraries/browse", params={"path": str(tmp_path / "nope")})
    assert resp.status_code == 400
    assert "不存在" in resp.json()["detail"]

    file_path = tmp_path / "file.txt"
    file_path.touch()
    resp = client.get("/api/libraries/browse", params={"path": str(file_path)})
    assert resp.status_code == 400
    assert "不是目录" in resp.json()["detail"]


def test_library_scan_uses_per_library_config(client, monkeypatch, tmp_path):
    """扫描任务应把每库的深度/排除规则传给 walk_once。"""
    from subangler.worker import tasks

    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    root = tmp_path / "scan-config-lib"
    root.mkdir()
    resp = client.post("/api/libraries", json={
        "root_path": str(root), "scan_depth": 3,
        "exclude_patterns": ["*sample*", "*.nfo"],
    })
    lib_id = resp.json()["id"]

    captured = {}
    real_walk = tasks.walk_once

    def fake_walk(path, *, scan_depth=None, exclude_patterns=None):
        captured.update(root=str(path), scan_depth=scan_depth, exclude_patterns=exclude_patterns)
        return real_walk(path, scan_depth=scan_depth, exclude_patterns=exclude_patterns)

    # 直接构造 TaskContext，避免 worker 线程；验证 run_scan_library 的取值逻辑。
    from subangler.config import get_config_store
    ctx = tasks.TaskContext(db_path=str(get_config_store().db_path), config_store=get_config_store())
    monkeypatch.setattr(tasks, "walk_once", fake_walk)
    monkeypatch.setattr(ctx, "orchestrator", lambda progress=None, job_id=None, **kw: MagicMock())
    tasks.run_scan_library(ctx, lib_id)

    assert captured["root"] == str(root)
    assert captured["scan_depth"] == 3
    assert captured["exclude_patterns"] == ["*sample*", "*.nfo"]


@pytest.mark.parametrize("cron,status", [
    ("*/10 * * * *", 201),
    ("0 3 * * MON", 201),
    ("30 21 * * TUE", 201),
    ("15 * * * *", 201),
    ("0 3 * * *", 201),
    ("*/2 * * * *", 400),
    ("0 3 * * BAD", 400),
    ("x y z", 400),
])
def test_create_library_validates_scan_cron(client, cron, status):
    """S12：创建媒体库时校验 scan_cron，四类周期合法，非法表达式 400。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    resp = client.post("/api/libraries", json={
        "root_path": f"D:/cron-validate-{status}-{cron.replace(' ', '-').replace('*', 'x')}",
        "scan_cron": cron,
    })
    assert resp.status_code == status


def test_update_library_validates_scan_cron(client):
    """S12：更新媒体库时也校验 scan_cron。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    lib_id = client.post("/api/libraries", json={"root_path": "D:/cron-update-lib"}).json()["id"]
    assert client.patch(f"/api/libraries/{lib_id}", json={"scan_cron": "0 3 * * MON"}).status_code == 200
    bad = client.patch(f"/api/libraries/{lib_id}", json={"scan_cron": "*/2 * * * *"})
    assert bad.status_code == 400 and "scan_cron" in bad.json()["detail"]


def test_scan_enqueue_dedup_and_mode(client):
    """S08：扫描入队去重、mode 参数、existing_mode 与 last_scan 字段。"""
    from subangler.config import get_config_store
    from subangler.core.models import Job

    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    resp = client.post("/api/libraries", json={"root_path": "D:/scan-enqueue-lib", "name": "q"})
    assert resp.status_code == 201
    lib_id = resp.json()["id"]
    item = next(x for x in client.get("/api/libraries").json()["items"] if x["id"] == lib_id)
    assert item["last_scan_at"] is None and item["last_scan"] is None

    first = client.post(f"/api/libraries/{lib_id}/scan")
    assert first.status_code == 200
    body = first.json()
    assert body["deduplicated"] is False
    assert body["existing_mode"] == "incremental"
    second = client.post(f"/api/libraries/{lib_id}/scan")
    assert second.json()["job_id"] == body["job_id"]
    assert second.json()["deduplicated"] is True
    assert second.json()["existing_mode"] == "incremental"

    from subangler.worker.tasks import TaskContext
    ctx = TaskContext(db_path=str(get_config_store().db_path), config_store=get_config_store())
    with ctx.SessionLocal() as s:
        jobs = [j for j in s.execute(__import__("sqlalchemy").select(Job)).scalars()
                if __import__("json").loads(j.payload_json).get("library_id") == lib_id]
        assert len(jobs) == 1
        assert __import__("json").loads(jobs[0].payload_json)["mode"] == "incremental"
    ctx.close()

    assert client.post(f"/api/libraries/{lib_id}/scan?mode=abc").status_code == 400


def test_scan_enqueue_full_dedup_reports_existing_mode(client):
    """S08：已有增量任务时请求全量 → 去重但要返回 existing_mode=incremental。"""
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    lib_id = client.post("/api/libraries", json={"root_path": "D:/scan-full-lib", "name": "f"}).json()["id"]
    first = client.post(f"/api/libraries/{lib_id}/scan?mode=full").json()
    assert first["existing_mode"] == "incremental"
    from subangler.config import get_config_store
    from subangler.core.models import Job
    from subangler.worker.tasks import TaskContext
    ctx = TaskContext(db_path=str(get_config_store().db_path), config_store=get_config_store())
    with ctx.SessionLocal() as s:
        jobs = [j for j in s.execute(__import__("sqlalchemy").select(Job)).scalars()
                if __import__("json").loads(j.payload_json).get("library_id") == lib_id]
        assert len(jobs) == 1
        assert __import__("json").loads(jobs[0].payload_json)["mode"] == "full"
    ctx.close()


def test_delete_library_cascades_dependents(client):
    """删除媒体库时需按外键依赖顺序清理字幕/候选/决策日志，否则报 FOREIGN KEY 错误。"""
    from sqlalchemy import create_engine, select, text
    from sqlalchemy.orm import sessionmaker
    from subangler.config import get_config_store
    from subangler.core.models import Base, CandidateRow, DecisionLog, MediaLibrary, Subtitle, Video

    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    resp = client.post("/api/libraries", json={"root_path": "/media/test-lib", "name": "test"})
    assert resp.status_code == 201
    lib_id = resp.json()["id"]

    # 直接向同一 DB 造关联数据（含外键引用）
    engine = create_engine(f"sqlite:///{get_config_store().db_path}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        s.execute(text("PRAGMA foreign_keys=ON"))
        v = Video(library_id=lib_id, path="/media/test-lib/a.mkv")
        s.add(v)
        s.flush()
        s.add(Subtitle(video_id=v.id, language="zh", path="/media/test-lib/a.zh.srt"))
        s.add(CandidateRow(video_id=v.id, language="en", provider="assrt",
                           external_id="x1", release_name="A.S01E01"))
        s.add(DecisionLog(video_id=v.id, step="scan_file", reason="/media/test-lib/a.mkv"))
        s.commit()

    resp = client.delete(f"/api/libraries/{lib_id}")
    assert resp.status_code == 200

    with Session() as s:
        assert s.execute(select(MediaLibrary).where(MediaLibrary.id == lib_id)).scalar_one_or_none() is None
        assert s.execute(select(Video).where(Video.library_id == lib_id)).scalars().all() == []
        assert s.execute(select(Subtitle)).scalars().all() == []
        assert s.execute(select(CandidateRow)).scalars().all() == []
        assert s.execute(select(DecisionLog)).scalars().all() == []


def test_login_returns_real_user_id(client):
    resp = client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    assert resp.status_code == 200
    assert resp.json()["id"] > 0
    assert resp.json()["username"] == "admin"


def test_provider_test_does_not_accumulate_failures(client, monkeypatch):
    """手动点「测试」失败不应累计熔断计数。"""
    import subangler.api.routes.providers as providers_routes
    from subangler.config import get_config_store
    from subangler.core.quota import QuotaManager

    monkeypatch.setattr(
        providers_routes, "probe_provider", lambda name: (False, "模拟失败"),
    )
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    for _ in range(10):
        resp = client.post("/api/providers/assrt/test")
        assert resp.status_code == 200
        assert resp.json()["ok"] is False

    quota = QuotaManager(str(get_config_store().db_path))
    health = {row["provider"]: row for row in quota.all_health()}
    assert health.get("assrt", {}).get("fail_count", 0) == 0
    quota.engine.dispose()


def test_requests_reuse_single_task_context(client):
    """路由依赖复用 lifespan 创建的 TaskContext，不再每请求建引擎。"""
    from starlette.requests import Request

    from subangler.api.deps import get_ctx

    ctx = app.state.ctx
    assert get_ctx(Request({"type": "http", "app": app, "headers": []})) is ctx
    engine = ctx.engine
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    assert client.get("/api/videos").status_code == 200
    assert client.get("/api/jobs").status_code == 200
    assert app.state.ctx.engine is engine


def test_video_stats_and_options_not_truncated(client):
    """总览统计与下拉选项查询全库，不受旧的 1000 条截断影响。"""
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker

    from subangler.config import get_config_store
    from subangler.core.models import MediaLibrary, Video

    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    engine = create_engine(f"sqlite:///{get_config_store().db_path}")
    Session = sessionmaker(bind=engine)
    with Session() as s:
        lib = s.execute(select(MediaLibrary)).scalars().first()
        if not lib:
            lib = MediaLibrary(root_path="/media/bulk", name="批量库", scan_cron="0 3 * * *", scan_depth=3, enabled=True)
            s.add(lib)
            s.flush()
        s.add_all([
            Video(library_id=lib.id, path=f"/media/bulk/{i}.mkv", title=f"B{i}", status="scanned")
            for i in range(1001)
        ])
        s.commit()
    engine.dispose()

    stats = client.get("/api/videos/stats")
    assert stats.status_code == 200
    body = stats.json()
    assert body["total"] == 1001
    assert body["missing_zh"] == 1001
    assert body["coverage"] == 0
    assert len(client.get("/api/videos/options").json()["items"]) == 1001


def test_update_library_root_path_rebases_video_and_subtitle(client, tmp_path):
    """S05：改根路径时级联更新该库视频与字幕记录的路径前缀。"""
    from subangler.config import get_config_store
    from subangler.core.models import MediaLibrary, Subtitle, Video

    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    old_root = str(tmp_path / "old")
    new_root = str(tmp_path / "new")
    from subangler.worker.tasks import TaskContext
    ctx = TaskContext(db_path=str(get_config_store().db_path), config_store=get_config_store())
    with ctx.SessionLocal() as s:
        lib = MediaLibrary(root_path=old_root, name="lib")
        s.add(lib); s.flush()
        v = Video(library_id=lib.id, path=old_root + "\\a.mkv", status="scanned")
        s.add(v); s.flush()
        s.add(Subtitle(video_id=v.id, language="zh", path=old_root + "\\a.zh.srt"))
        s.commit()
        lib_id = lib.id

    resp = client.patch(f"/api/libraries/{lib_id}", json={"root_path": new_root})
    assert resp.status_code == 200
    with ctx.SessionLocal() as s:
        v = s.execute(__import__("sqlalchemy").select(Video)).scalar_one()
        sub = s.execute(__import__("sqlalchemy").select(Subtitle)).scalar_one()
        assert v.path == new_root + "\\a.mkv"
        assert sub.path == new_root + "\\a.zh.srt"
    ctx.close()


def test_job_times_carry_utc_marker(client):
    """任务/决策日志的时间必须带 Z，否则前端按本地时间解析会差 8 小时。"""
    assert client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"}).status_code == 200
    from subangler.core.models import DecisionLog, Job
    from subangler.main import app

    ctx = app.state.ctx
    with ctx.SessionLocal() as session:
        job = Job(type="scan_library", payload_json='{"library_id": 1}')
        session.add(job)
        session.flush()
        session.add(DecisionLog(job_id=job.id, step="scan_summary", reason="done"))
        session.commit()
        job_id = job.id

    item = next(x for x in client.get("/api/jobs").json()["items"] if x["id"] == job_id)
    assert item["created_at"].endswith("Z")
    assert item["finished_at"] is None
    detail = client.get(f"/api/jobs/{job_id}").json()
    assert detail["created_at"].endswith("Z")
    logs = client.get(f"/api/jobs/{job_id}/decisions").json()["items"]
    assert logs and all(x["created_at"].endswith("Z") for x in logs)
