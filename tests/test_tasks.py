"""任务层测试：扫描入库、下载任务、决策日志、视频列表 API。用 mock kernel。"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from subangler.auth import AuthManager, init_auth_from_config, set_auth_manager
from subangler.config import ConfigError, ConfigStore, get_config_store, reset_config_store
from subangler.core.models import DecisionLog, Job, MediaLibrary, Subtitle, Video
from subangler.core.orchestrator import DownloadOutcome
from subangler.main import app
from subangler.worker.tasks import TaskContext, run_download_batch, run_scan_library, set_job_state


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-123")
    db = tmp_path / "app.db"
    store = ConfigStore(db_path=db, secret_path=tmp_path / "secret.key")
    c = TaskContext(db_path=str(db), config_store=store)
    return c


def _make_one_video(ctx, path="/media/a.mkv"):
    """建一个媒体库 + 单个 scanned 视频，返回 video id。"""
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media", name="TV")
        session.add(lib); session.flush()
        session.add(Video(library_id=lib.id, path=path, status="scanned"))
        session.commit()
        return session.execute(select(Video)).scalar_one().id


def test_task_context_honors_explicit_zero_min_score(ctx):
    """显式设置的 0 不应被当作“未设置”回落到 60。"""
    ctx.config_store.set("providers.min_score", 0)
    assert ctx.orchestrator().config.min_score == 0


def test_set_job_state_writes_finished_at(ctx):
    """终态任务记录完成时间，重新运行则清空。"""
    with ctx.SessionLocal() as session:
        job = Job(type="scan_library", payload_json="{}", state="PENDING")
        session.add(job)
        session.commit()
        job_id = job.id
        created_at = job.created_at

    set_job_state(ctx, job_id, "SUCCESS", 100)
    with ctx.SessionLocal() as session:
        job = session.get(Job, job_id)
        assert job.finished_at is not None
        assert job.finished_at >= created_at

    set_job_state(ctx, job_id, "RUNNING")
    with ctx.SessionLocal() as session:
        assert session.get(Job, job_id).finished_at is None


def test_scan_error_code_surfaces_on_job(ctx, tmp_path, monkeypatch):
    """S08：run_scan_library 抛 ScanError 后，runner 失败分支要把 error_code 落到任务。"""
    from subangler.worker.tasks import ScanError

    root = tmp_path / "empty-lib"
    root.mkdir()
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path=str(root), name="TV")
        session.add(lib)
        session.flush()
        session.add(Video(library_id=lib.id, path=str(root / "gone.mkv"), status="scanned"))
        session.add(Job(type="scan_library", payload_json="{}", state="RUNNING"))
        session.commit()
        lib_id, job_id = lib.id, session.execute(__import__("sqlalchemy").select(Job)).scalar_one().id

    # 模拟 runner 失败分支（S08 改动：error_code 取自异常）
    try:
        run_scan_library(ctx, lib_id, job_id)
    except Exception as exc:
        set_job_state(ctx, job_id, "FAILED",
                      error_code=getattr(exc, "error_code", None) or "EXCEPTION",
                      error_message=str(exc))
    with ctx.SessionLocal() as session:
        job = session.get(Job, job_id)
        assert job.state == "FAILED"
        assert job.error_code == "LIBRARY_EMPTY"


def fake_video(path, langs=None):
    v = MagicMock()
    v.name = path.rsplit("/", 1)[-1]
    v.__str__ = lambda self: v.name
    setattr(v, "path", path)
    v.subtitle_languages = langs or set()
    return v


def test_scan_library_persists_videos(ctx, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    (root / "Show.S01E01.mkv").touch()
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path=str(root), name="TV")
        session.add(lib)
        session.commit()
        lib_id = lib.id

    with patch.object(ctx, "orchestrator") as mock_orch_factory:
        orch = MagicMock()
        orch.scan_videos.return_value = [{
            "path": str(root / "Show.S01E01.mkv"), "name": "Show.S01E01.mkv",
            "title": "Show", "year": 2026, "season": 1, "episode": 1,
            "hashes": {}, "frame_rate": 23.976, "subtitle_languages": [],
            "duration": 600,
        }]
        mock_orch_factory.return_value = orch
        result = run_scan_library(ctx, lib_id)

    assert result["added"] == 1
    with ctx.SessionLocal() as session:
        rows = session.execute(select(Video)).scalars().all()
        assert len(rows) == 1
        assert rows[0].season == 1 and rows[0].episode == 1
        assert rows[0].mtime_ns is not None and rows[0].file_size is not None


def test_scan_library_passes_job_id_to_orchestrator(ctx, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path=str(root), name="TV")
        session.add(lib)
        session.flush()
        job = Job(type="scan_library", payload_json="{}", state="RUNNING")
        session.add(job)
        session.commit()
        lib_id, job_id = lib.id, job.id

    with patch.object(ctx, "orchestrator") as mock_orch_factory:
        orch = MagicMock()
        orch.scan_videos.return_value = []
        mock_orch_factory.return_value = orch
        run_scan_library(ctx, lib_id, job_id=job_id)

    assert mock_orch_factory.call_args.kwargs["job_id"] == job_id


def test_download_batch_updates_video_status(ctx):
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media")
        session.add(lib)
        session.flush()
        video = Video(library_id=lib.id, path="/media/Show.S01E01.mkv", status="scanned")
        session.add(video)
        session.flush()
        job = Job(type="download_batch", payload_json="{}", state="RUNNING")
        session.add(job)
        session.commit()
        vid, job_id = video.id, job.id

    with patch.object(ctx, "orchestrator") as mock_orch_factory:
        orch = MagicMock()
        orch.download_video.return_value = [DownloadOutcome(
            video_path="/media/Show.S01E01.mkv", language="zh", status="downloaded",
            provider="fake", score=90, subtitle_path="/media/Show.S01E01.zh.srt",
        )]
        mock_orch_factory.return_value = orch
        # 调用方即使显式传英文，也被固定为单中文（orch.config.languages 会被强制为 zh）。
        result = run_download_batch(ctx, [vid], languages=["en"], job_id=job_id)

    assert orch.config.languages == ["zh"]
    assert result["downloaded"] == 1
    with ctx.SessionLocal() as session:
        v = session.get(Video, vid)
        assert v.status == "has_subtitle"
        subs = session.execute(select(Subtitle)).scalars().all()
        assert len(subs) == 1
        assert subs[0].language == "zh"
        logs = session.execute(
            select(DecisionLog).where(DecisionLog.job_id == job_id).order_by(DecisionLog.id)
        ).scalars().all()
        steps = [log.step for log in logs]
        assert steps[-2:] == ["download_result", "download_summary"]
        assert "/media/Show.S01E01.zh.srt" in (logs[-2].reason or "")
        assert "成功 1 个，失败 0 个" in (logs[-1].reason or "")
        assert session.get(Job, job_id).error_message is None


def test_download_all_failed_marks_video_needs_attention(ctx):
    """全部语言下载失败/无候选 → 视频标记 needs_attention（字幕异常），供筛选。"""
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media")
        session.add(lib)
        session.flush()
        video = Video(library_id=lib.id, path="/media/Fail.Show.mkv", status="scanned")
        session.add(video)
        session.commit()
        vid = video.id

    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.return_value = [
            DownloadOutcome(video_path="/media/Fail.Show.mkv", language="zh", status="no_candidate", reason="boom"),
        ]
        factory.return_value = orch
        run_download_batch(ctx, [vid])

    with ctx.SessionLocal() as session:
        assert session.get(Video, vid).status == "needs_attention"


def test_api_libraries_and_videos(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv("SUBANGLER_DB_PATH", str(tmp_path / "app.db"))
    reset_config_store()
    set_auth_manager(AuthManager(db_path=str(tmp_path / "auth.db")))
    init_auth_from_config(db_path=str(tmp_path / "auth.db"))

    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media", name="TV")
        session.add(lib)
        session.flush()
        session.add(Video(library_id=lib.id, path="/media/a.mkv", status="scanned"))
        session.commit()

    with TestClient(app) as client:
        assert client.get("/api/libraries").status_code == 401
        r = client.post("/api/auth/login", json={"username": "admin", "password": "test-pass-123"})
        assert r.status_code == 200

        r = client.get("/api/libraries")
        assert r.status_code == 200
        assert len(r.json()["items"]) == 1

        r = client.get("/api/videos?status=missing_zh")
        assert r.status_code == 200
        assert len(r.json()["items"]) == 1

        r = client.post("/api/jobs/download", json={"video_ids": [1], "languages": ["en"]})
        assert r.status_code == 200
        job_id = r.json()["job_id"]
        # 系统固定为单中文：即便传英文，落库的也是中文语言。
        with ctx.SessionLocal() as session:
            created_job = session.get(Job, job_id)
            assert json.loads(created_job.payload_json)["languages"] == ["zh"]
        assert job_id > 0

        r = client.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        assert r.json()["state"] in ("PENDING", "RUNNING")

        r = client.get(f"/api/jobs/{job_id}/decisions")
        assert r.status_code == 200
        assert "items" in r.json()

        # 决策日志返回最近记录（含 id），大库扫描时最新的文件列表不会被截断。
        with ctx.SessionLocal() as session:
            for i in range(3):
                session.add(DecisionLog(
                    job_id=job_id, step="scan_file", reason=f"/media/{i}.mkv",
                    candidate_json=json.dumps({"index": i + 1, "total": 3, "path": f"/media/{i}.mkv"}),
                ))
            session.commit()
        items = client.get(f"/api/jobs/{job_id}/decisions").json()["items"]
        assert [item["reason"] for item in items] == ["/media/0.mkv", "/media/1.mkv", "/media/2.mkv"]
        assert all(isinstance(item["id"], int) for item in items)

    reset_config_store()


def test_orchestrator_is_always_single_chinese(ctx):
    """系统固定为单中文：编排语言恒为 zh，且不再有多语言配置项。"""
    orch = ctx.orchestrator()
    assert orch.config.languages == ["zh"]
    assert orch.config.single_file is False
    with pytest.raises(ConfigError):
        ctx.config_store.get("general.chinese_only")


def test_orchestrator_reads_selection_mode(ctx):
    """编排层从配置读取选片策略与字幕源顺序。"""
    ctx.config_store.set("providers.selection_mode", "order")
    ctx.config_store.set("providers.priority", ["assrt", "zimuku"])
    orch = ctx.orchestrator()
    assert orch.config.selection_mode == "order"
    assert orch.config.provider_order == ["assrt", "zimuku"]


def test_batch_passes_external_subtitle_languages_from_db(ctx):
    """Worker 从数据库 Subtitle 表查出已有外挂语言，传给编排层用于 skip_existing 判断。"""
    vid = _make_one_video(ctx)
    with ctx.SessionLocal() as session:
        session.add_all([
            Subtitle(video_id=vid, language="zh", path="/media/a.zh.srt", provider="fake", score=90),
            Subtitle(video_id=vid, language="en", path="/media/a.en.srt", provider="fake", score=90),
        ])
        session.commit()
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.config.languages = ["zh"]
        orch.download_video.return_value = []
        factory.return_value = orch
        run_download_batch(ctx, [vid])
        orch.download_video.assert_called_once_with(
            "/media/a.mkv", existing_languages={"zh", "en"}, cached=None)


def test_batch_skips_missing_video(ctx):
    """S14：队列里的旧任务含失联视频时跳过，不把 missing 覆盖成 needs_attention。"""
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media", name="TV")
        session.add(lib)
        session.flush()
        session.add(Video(library_id=lib.id, path="/media/gone.mkv", status="missing"))
        session.commit()
        missing_id = session.execute(
            select(Video.id).where(Video.path == "/media/gone.mkv")
        ).scalar_one()

    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.config.languages = ["zh"]
        orch.download_video.return_value = []
        factory.return_value = orch
        result = run_download_batch(ctx, [missing_id])

    orch.download_video.assert_not_called()
    assert result["total"] == 0
    with ctx.SessionLocal() as session:
        assert session.get(Video, missing_id).status == "missing"


def test_batch_passes_cached_metadata_from_db(ctx):
    """S14：指纹完整的视频把库内元数据传给编排层，避免下载时重新 refine。"""
    from subangler.core.subliminal_adapter import REFINE_VERSION
    vid = _make_one_video(ctx)
    with ctx.SessionLocal() as session:
        session.execute(update(Video).where(Video.id == vid).values(
            mtime_ns=123456789, file_size=1024, refine_ver=REFINE_VERSION,
            title="Cached", year=2020, season=1, episode=3,
            video_hash="deadbeef", embedded_langs="zh,en",
        ))
        session.commit()

    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.config.languages = ["zh"]
        orch.download_video.return_value = []
        factory.return_value = orch
        run_download_batch(ctx, [vid])

    kwargs = orch.download_video.call_args.kwargs
    assert kwargs["cached"]["mtime_ns"] == 123456789
    assert kwargs["cached"]["file_size"] == 1024
    assert kwargs["cached"]["title"] == "Cached"
    assert kwargs["cached"]["episode"] == 3
    assert kwargs["cached"]["video_hash"] == "deadbeef"
    assert kwargs["cached"]["embedded_langs"] == "zh,en"


def test_existing_subtitle_kept_as_has_subtitle(ctx):
    """已有字幕（含历史英文字幕 / 内嵌轨）中文轮失败也不降级为字幕异常。"""
    vid = _make_one_video(ctx)
    with ctx.SessionLocal() as session:
        session.add(Subtitle(video_id=vid, language="en", path="/media/a.en.srt",
                             provider="fake", score=90))
        session.execute(update(Video).where(Video.id == vid).values(status="has_subtitle"))
        session.commit()
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.config.languages = ["zh"]
        orch.download_video.return_value = [
            DownloadOutcome(video_path="/media/a.mkv", language="zh", status="no_candidate")
        ]
        factory.return_value = orch
        run_download_batch(ctx, [vid])
    with ctx.SessionLocal() as session:
        assert session.get(Video, vid).status == "has_subtitle"


def test_decision_log_persists_language(ctx):
    """on_decision 回调落库时写入 language 列，前端不再靠顺序猜语言。"""
    vid = _make_one_video(ctx)
    captured: dict = {}

    def fake_orchestrator(**kwargs):
        captured["on_decision"] = kwargs["on_decision"]
        return MagicMock()

    with patch("subangler.worker.tasks.DownloadOrchestrator", side_effect=fake_orchestrator):
        ctx.orchestrator()
    # 模拟编排层发出一条带 lang 的决策
    captured["on_decision"]({"step": "scored", "video_id": vid, "lang": "zh", "score": 90})

    with ctx.SessionLocal() as session:
        row = session.execute(select(DecisionLog)).scalar_one()
        assert row.language == "zh"


# ---------------- 配额等待（任务层） ----------------
def _make_videos(ctx, paths):
    """同一媒体库下批量建视频，避免重复插入 root_path 触发唯一约束。"""
    with ctx.SessionLocal() as session:
        lib = session.execute(select(MediaLibrary)).scalars().first()
        if lib is None:
            lib = MediaLibrary(root_path="/media", name="TV")
            session.add(lib); session.flush()
        ids = []
        for path in paths:
            video = Video(library_id=lib.id, path=path, status="scanned")
            session.add(video); session.flush()
            ids.append(video.id)
        session.commit()
        return ids


def _make_job(ctx):
    with ctx.SessionLocal() as session:
        job = Job(type="download_batch", payload_json="{}", state="RUNNING")
        session.add(job)
        session.commit()
        return job.id


@pytest.mark.parametrize("status", ["no_candidate", "below_threshold"])
def test_no_result_counts_as_failed_for_job(ctx, status):
    """0 成功 + 全部无候选/低分：任务判 FAILED，不能被误判为 SUCCESS。"""
    vid = _make_one_video(ctx)
    job_id = _make_job(ctx)
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.return_value = [DownloadOutcome(
            video_path="/media/a.mkv", language="zh", status=status,
            reason="最高分 0 < 阈值 60")]
        factory.return_value = orch
        result = run_download_batch(ctx, [vid], job_id=job_id)

    assert result["downloaded"] == 0
    assert result["failed"] == 1
    assert result["quota_pending"] == 0
    with ctx.SessionLocal() as session:
        job = session.get(Job, job_id)
        assert (job.state, job.error_code) == ("FAILED", "PARTIAL_FAILURE")
        assert "成功 0 个，失败 1 个" in (job.error_message or "")


def test_wait_fn_slices_and_reports_progress(ctx, monkeypatch):
    """wait_fn 每片不超过 5 秒，并把「等待 … 配额恢复」进度文案交给 progress。"""
    from types import SimpleNamespace

    vid = _make_one_video(ctx)
    clock = [0.0]
    sleeps: list[float] = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("subangler.worker.tasks.time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=fake_sleep))
    captured: dict = {}

    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.return_value = []
        factory.return_value = orch
        run_download_batch(ctx, [vid], progress=lambda pct, msg: captured.setdefault("msgs", []).append((pct, msg)))
        wait_fn = factory.call_args.kwargs["wait_fn"]

    with patch.object(ctx.quota, "is_available", return_value=(False, "")):
        assert wait_fn({"assrt": 12.0}) is True
    assert sleeps == [5.0, 5.0, 2.0]
    assert all(s <= 5 for s in sleeps)
    assert any("等待 assrt 配额恢复" in msg for _, msg in captured["msgs"])
    assert any("约 12 秒" in msg for _, msg in captured["msgs"])


def test_quota_pending_keeps_video_status_and_partial_job(ctx):
    """配额未处理：视频仍是缺字幕，任务 PARTIAL + QUOTA_PENDING，不标字幕异常。"""
    vid = _make_one_video(ctx)
    job_id = _make_job(ctx)
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.return_value = [DownloadOutcome(
            video_path="/media/a.mkv", language="zh", status="quota_pending",
            reason="没有可用源的达标候选")]
        factory.return_value = orch
        result = run_download_batch(ctx, [vid], job_id=job_id)

    assert result["quota_pending"] == 1
    with ctx.SessionLocal() as session:
        assert session.get(Video, vid).status == "scanned"
        job = session.get(Job, job_id)
        assert (job.state, job.error_code) == ("PARTIAL", "QUOTA_PENDING")
        assert "配额未处理 1" in (job.error_message or "")
        logs = session.execute(select(DecisionLog).order_by(DecisionLog.id)).scalars().all()
        assert any("配额等待超出上限" in (row.reason or "") for row in logs)


def test_mixed_downloaded_and_pending_is_partial(ctx):
    """有成功也有配额未处理：任务 PARTIAL，摘要同时显示两项统计。"""
    vids = _make_videos(ctx, [f"/media/a{i}.mkv" for i in range(2)])
    job_id = _make_job(ctx)
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.side_effect = [
            [DownloadOutcome(video_path=v, language="zh", status="downloaded",
                             provider="fake", subtitle_path=f"{v}.zh.srt")] if i == 0
            else [DownloadOutcome(video_path=v, language="zh", status="quota_pending")]
            for i, v in enumerate(["/media/a0.mkv", "/media/a1.mkv"])
        ]
        factory.return_value = orch
        result = run_download_batch(ctx, vids, job_id=job_id)

    assert result["downloaded"] == 1 and result["quota_pending"] == 1
    with ctx.SessionLocal() as session:
        job = session.get(Job, job_id)
        assert job.state == "PARTIAL"
        assert "成功 1 个" in (job.error_message or "") and "配额未处理 1" in (job.error_message or "")


def test_all_throttled_does_not_wait(ctx):
    """全部熔断按旧行为失败；空等待集合直接返回 False，不产生等待。"""
    vid = _make_one_video(ctx)
    job_id = _make_job(ctx)
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.return_value = [DownloadOutcome(
            video_path="/media/a.mkv", language="zh", status="throttled", reason="熔断")]
        factory.return_value = orch
        result = run_download_batch(ctx, [vid], job_id=job_id)
        wait_fn = factory.call_args.kwargs["wait_fn"]
    assert result["failed"] == 1 and result["quota_pending"] == 0
    assert wait_fn({}) is False
    with ctx.SessionLocal() as session:
        assert session.get(Job, job_id).state == "FAILED"


def test_orchestrator_reads_quota_wait_config(ctx):
    """三个配额等待配置键由任务层读取并传给编排层，关闭开关生效。"""
    ctx.config_store.set("providers.quota_wait_enabled", False)
    ctx.config_store.set("providers.quota_wait_max_seconds", 120)
    ctx.config_store.set("providers.quota_wait_max_retries", 4)
    cfg = ctx.orchestrator().config
    assert cfg.quota_wait_enabled is False
    assert cfg.quota_wait_max_seconds == 120
    assert cfg.quota_wait_max_retries == 4


def test_minute_quota_many_videos_does_not_create_jobs(ctx):
    """分钟级配额反复等待仍在同一任务内处理完，不新建任务、不改 job 表行数。"""
    vids = _make_videos(ctx, [f"/media/b{i}.mkv" for i in range(4)])
    job_id = _make_job(ctx)
    with ctx.SessionLocal() as session:
        before = session.execute(select(Job.id)).scalars().all()
    with patch.object(ctx, "orchestrator") as factory:
        orch = MagicMock()
        orch.download_video.return_value = [DownloadOutcome(
            video_path="/media/b0.mkv", language="zh", status="quota_pending")]
        factory.return_value = orch
        result = run_download_batch(ctx, vids, job_id=job_id)
    with ctx.SessionLocal() as session:
        after = session.execute(select(Job.id)).scalars().all()
    assert before == after
    assert result["total"] == 4 and result["quota_pending"] == 4


def test_quota_wait_fields_land_in_decision_log(ctx):
    """配额等待的附加字段（等待秒数/触发方、换源链路）落库，供任务页展示。"""
    orch = ctx.orchestrator()
    orch._log("quota_wait", provider="assrt", trigger="local", wait_seconds=42, reason="等待")
    orch._log("quota_fallback", from_provider="assrt", to_provider="subdl", score=80)

    with ctx.SessionLocal() as session:
        rows = session.execute(select(DecisionLog).order_by(DecisionLog.id)).scalars().all()
    wait = [r for r in rows if r.step == "quota_wait"][-1]
    assert json.loads(wait.candidate_json or "{}") == {"trigger": "local", "wait_seconds": 42}
    fallback = [r for r in rows if r.step == "quota_fallback"][-1]
    assert json.loads(fallback.candidate_json or "{}") == {
        "from_provider": "assrt", "to_provider": "subdl"}


def test_decision_log_keeps_candidates_over_extra_fields(ctx):
    """带候选列表的日志不被附加字段覆盖（scored 等步骤仍展示候选评分）。"""
    orch = ctx.orchestrator()
    orch._log("quota_wait", candidates=[{"provider": "assrt"}], wait_seconds=99)
    with ctx.SessionLocal() as session:
        row = session.execute(select(DecisionLog).order_by(DecisionLog.id.desc())).scalars().first()
    assert json.loads(row.candidate_json) == [{"provider": "assrt"}]
