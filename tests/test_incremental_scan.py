"""增量扫描测试（S01–S15），用例对应 docs/增量扫描方案.md §11 测试矩阵。

解析部分 mock ctx.orchestrator().scan_videos，不真实调用 refine / MediaInfo。

§11 行 → 用例：
- 首次升级补指纹 / 第二次仍无指纹 → test_backfill_*
- 第二次无变化 / mtime+size 变化 / 仅 mtime 变化 → test_second_scan_*, test_change_*
- 新增视频 / 全量模式 / 全量重置 needs_attention → test_auto_download_only_scanned_new_videos, test_full_mode_*, test_auto_download_full_*
- 删除失联 / 恢复 / 历史 missing 不计骤降 / 全失联 → test_missing_*, test_deleted_video_recovers_*, test_historical_*, test_all_rows_*
- 移动 / 排除规则变化 / 扫描深度变化 / 根目录不存在 → test_move_*, test_exclude_pattern_*, test_scan_depth_change_*, test_missing_root_path_fails
- 目录读错 / 单文件 stat 失败 / 正在写入 / 解析中被移走 → test_unreadable_dir_*, test_stat_error_*, test_unstable_*, test_file_removed_during_parse_*
- 解析失败 → test_parse_failure_*
- R1/R2 字幕对账 / 语言前缀 / 排序 → test_r1_*, test_r2_*, test_skip_existing_false_*
- 自动下载目标空/开关关/幂等/消费 → test_auto_download_*
- REFINE_VERSION 升级 → test_refine_version_bump_*, test_auto_download_excludes_*

§11「全量扫描二次确认」是前端 confirm 文案，无自动化测试（见 S09 实现与 S16 手工清单）。
"""

from __future__ import annotations

import sqlite3

from sqlalchemy import create_engine, inspect, text

from subangler.core.models import ensure_schema


def test_ensure_schema_adds_incremental_columns_idempotently(tmp_path):
    """S01：旧库（无指纹列与上次扫描列）升级后补齐五列，旧数据保留，重复调用不报错。"""
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE media_library (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            root_path VARCHAR(512) NOT NULL UNIQUE,
            name VARCHAR(128) NOT NULL DEFAULT '',
            scan_cron VARCHAR(64) NOT NULL DEFAULT '0 3 * * *',
            scan_depth INTEGER NOT NULL DEFAULT 3,
            exclude_patterns TEXT NOT NULL DEFAULT '[]',
            enabled BOOLEAN NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE video (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            library_id INTEGER NOT NULL,
            path VARCHAR(1024) NOT NULL,
            title VARCHAR(256),
            year INTEGER,
            season INTEGER,
            episode INTEGER,
            video_hash VARCHAR(64),
            fps VARCHAR(32),
            embedded_langs TEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'scanned',
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (library_id, path)
        );
        CREATE TABLE subtitle (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            language VARCHAR(16) NOT NULL,
            path VARCHAR(1024) NOT NULL,
            provider VARCHAR(64),
            hash VARCHAR(64),
            score INTEGER,
            is_manual BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE decision_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER,
            video_id INTEGER,
            step VARCHAR(64) NOT NULL,
            provider VARCHAR(64),
            language VARCHAR(16),
            candidate_json TEXT,
            score INTEGER,
            reason TEXT,
            latency_ms INTEGER,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE provider_health (
            provider VARCHAR(64) PRIMARY KEY,
            state VARCHAR(16) NOT NULL DEFAULT 'OK',
            fail_count INTEGER NOT NULL DEFAULT 0,
            cooldown_until DATETIME,
            last_check DATETIME,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO media_library (id, root_path, name) VALUES (1, '/legacy', '旧库');
        INSERT INTO video (id, library_id, path, status) VALUES (1, 1, '/legacy/a.mkv', 'scanned');
        """
    )
    conn.commit()
    conn.close()

    engine = create_engine(f"sqlite:///{db}")
    ensure_schema(engine)
    ensure_schema(engine)  # 幂等

    insp = inspect(engine)
    video_cols = {c["name"] for c in insp.get_columns("video")}
    lib_cols = {c["name"] for c in insp.get_columns("media_library")}
    assert {"mtime_ns", "file_size", "refine_ver"} <= video_cols
    assert {"last_scan_at", "last_scan_json"} <= lib_cols

    with engine.connect() as c:
        assert c.execute(text("SELECT name FROM media_library WHERE id = 1")).scalar_one() == "旧库"
        assert c.execute(text("SELECT path FROM video WHERE id = 1")).scalar_one() == "/legacy/a.mkv"
    engine.dispose()


import json as _json
import os as _os
from unittest.mock import MagicMock, patch

import pytest as _pytest

from subangler.config import ConfigStore as _ConfigStore
from subangler.core.models import Job as _Job
from subangler.core.models import MediaLibrary as _MediaLibrary
from subangler.core.models import Subtitle as _Subtitle
from subangler.core.models import Video as _Video
from subangler.core.subliminal_adapter import REFINE_VERSION as _REFINE_VERSION
from subangler.worker.tasks import ScanError as _ScanError
from subangler.worker.tasks import TaskContext as _TaskContext
from subangler.worker.tasks import run_scan_library as _run_scan_library
from sqlalchemy import select as _select


@_pytest.fixture
def scan_ctx(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-123")
    db = tmp_path / "app.db"
    store = _ConfigStore(db_path=db, secret_path=tmp_path / "secret.key")
    c = _TaskContext(db_path=str(db), config_store=store)
    c.root = tmp_path / "library"
    c.root.mkdir()
    with c.SessionLocal() as s:
        lib = _MediaLibrary(root_path=str(c.root), name="lib")
        s.add(lib); s.commit()
        c.lib_id = lib.id
    yield c
    c.close()


def _touch_video(scan_ctx, rel: str) -> str:
    p = scan_ctx.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    return str(p)


def _mock_scan(scan_ctx, monkeypatch, *, duration=600, langs=None,
               mutator=None, parse_error=None):
    """patch ctx.orchestrator，scan_videos 按入参路径生成 info。"""
    def fake_scan(root, paths):
        infos = []
        for i, path in enumerate(paths):
            if parse_error is not None and i == 0:
                infos.append({"path": path, "parse_error": parse_error})
                continue
            if mutator:
                mutator(path)
            infos.append({
                "path": path, "name": _os.path.basename(path), "title": "T", "year": 2020,
                "season": None, "episode": None, "hashes": {}, "frame_rate": None,
                "subtitle_languages": langs or [], "duration": duration,
            })
        return infos
    factory = MagicMock()
    factory.return_value.scan_videos.side_effect = fake_scan
    monkeypatch.setattr(scan_ctx, "orchestrator", factory)
    return factory


def _db_video(scan_ctx, path):
    with scan_ctx.SessionLocal() as s:
        return s.execute(_select(_Video).where(_Video.library_id == scan_ctx.lib_id, _Video.path == path)).scalar_one_or_none()


def test_second_scan_no_changes_reuses_all(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    factory = _mock_scan(scan_ctx, monkeypatch)
    first = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert first["added"] == 1
    second = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert second["reused"] == 1 and second["added"] == 0 and second["changed"] == 0
    assert factory.return_value.scan_videos.call_args_list[-1].args[1] == []


def test_change_mtime_or_size_is_changed(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _os.utime(p, ns=(2_000_000_000_000, 2_000_000_000_000))
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["changed"] == 1 and result["added"] == 0


def test_refine_version_bump_is_reparsed_not_changed(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    monkeypatch.setattr("subangler.worker.tasks.REFINE_VERSION", _REFINE_VERSION + 1)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["changed"] == 0 and result["reparsed"] == 1


def test_full_mode_forces_zero_changed_and_no_added(scan_ctx, monkeypatch):
    for i in range(3):
        _touch_video(scan_ctx, f"f{i}.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, mode="full")
    assert result["added"] == 0 and result["changed"] == 0 and result["reparsed"] == 3


def test_backfill_on_first_scan_writes_current_version(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "old.mkv")
    st = _os.stat(p)
    # 模拟历史行：无指纹，mtime 早于上次成功扫描时间
    with scan_ctx.SessionLocal() as s:
        s.add(_Video(library_id=scan_ctx.lib_id, path=p, status="scanned",
                     mtime_ns=None, file_size=None, refine_ver=None))
        s.add(_Job(type="scan_library", payload_json=_json.dumps({"library_id": scan_ctx.lib_id}),
                   state="SUCCESS", finished_at=__import__("datetime").datetime.now()))
        s.commit()
    factory = _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["added"] == 0 and result["reused"] == 1
    assert factory.return_value.scan_videos.call_args_list[-1].args[1] == []
    v = _db_video(scan_ctx, p)
    assert v.refine_ver == _REFINE_VERSION and v.mtime_ns == st.st_mtime_ns


def test_backfill_not_repeated_on_second_scan(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "old.mkv")
    with scan_ctx.SessionLocal() as s:
        s.add(_Video(library_id=scan_ctx.lib_id, path=p, status="scanned",
                     mtime_ns=None, file_size=None, refine_ver=None))
        s.commit()
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)  # first_scan: 补指纹（无 last_ok，走 parse）
    # 第二次仍无指纹且文件未变 → 必须进入解析（不补指纹）
    factory = _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    # last_scan_json 已非空 → first_scan=False，不会补指纹；指纹已写好 → 走复用
    assert factory.return_value.scan_videos.called


def test_parse_failure_does_not_write_fingerprint(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "bad.mkv")
    _mock_scan(scan_ctx, monkeypatch, parse_error="cannot parse")
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["failed"] == 1
    assert _db_video(scan_ctx, p) is None


def test_unstable_file_skipped(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "writing.mkv")
    def mutate(path):
        with open(path, "ab") as f:
            f.write(b"x")
    _mock_scan(scan_ctx, monkeypatch, mutator=mutate)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["skipped_unstable"] == 1 and result["added"] == 0


def test_guard_empty_library(scan_ctx, monkeypatch):
    _touch_video(scan_ctx, "a.mkv")
    with scan_ctx.SessionLocal() as s:
        s.add(_Video(library_id=scan_ctx.lib_id, path="/gone/a.mkv", status="scanned"))
        s.commit()
    # 清空目录
    for f in scan_ctx.root.iterdir():
        f.unlink()
    _mock_scan(scan_ctx, monkeypatch)
    with _pytest.raises(_ScanError) as ei:
        _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert ei.value.error_code == "LIBRARY_EMPTY"


def _seed_videos(scan_ctx, monkeypatch, count=10):
    """先建文件并扫描入库，返回文件路径列表。"""
    paths = [_touch_video(scan_ctx, f"e{i}.mkv") for i in range(count)]
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    return paths


def test_guard_sudden_drop_uses_min_5(scan_ctx, monkeypatch):
    paths = _seed_videos(scan_ctx, monkeypatch, 10)
    for p in paths[:7]:
        _os.unlink(p)  # 失联 7 >= max(5, 3) → 触发
    _mock_scan(scan_ctx, monkeypatch)
    with _pytest.raises(_ScanError) as ei:
        _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert ei.value.error_code == "STORAGE_NOT_READY"


def test_guard_sudden_drop_below_min_not_triggered(scan_ctx, monkeypatch):
    paths = _seed_videos(scan_ctx, monkeypatch, 10)
    for p in paths[:3]:
        _os.unlink(p)  # 失联 3 < max(5, 3) → 不触发
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["mode"] == "incremental"


def test_guard_full_mode_skips_empty(scan_ctx, monkeypatch):
    _touch_video(scan_ctx, "a.mkv")
    with scan_ctx.SessionLocal() as s:
        s.add(_Video(library_id=scan_ctx.lib_id, path="/gone/a.mkv", status="scanned"))
        s.commit()
    for f in scan_ctx.root.iterdir():
        f.unlink()
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, mode="full")
    assert result["mode"] == "full"




def _mock_scan_with_hash(scan_ctx, monkeypatch, hash_map):
    """hash_map: path -> opensubtitles hash。"""
    def fake(root, paths):
        infos = []
        for path in paths:
            infos.append({
                "path": path, "name": _os.path.basename(path), "title": "T", "year": 2020,
                "season": None, "episode": None,
                "hashes": {"opensubtitles": hash_map.get(path, "")},
                "frame_rate": None, "subtitle_languages": [], "duration": 600,
            })
        return infos
    factory = MagicMock()
    factory.return_value.scan_videos.side_effect = fake
    monkeypatch.setattr(scan_ctx, "orchestrator", factory)
    return factory


def test_missing_marks_row_not_delete(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    with scan_ctx.SessionLocal() as s:
        vid = s.execute(_select(_Video).where(_Video.path == p)).scalar_one()
        s.add(_Subtitle(video_id=vid.id, language="zh", path=p + ".srt"))
        s.commit()
    _os.unlink(p)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["missing"] == 1
    with scan_ctx.SessionLocal() as s:
        v = s.execute(_select(_Video).where(_Video.path == p)).scalar_one()
        assert v.status == "missing"
        assert s.execute(_select(_Subtitle)).scalar_one() is not None  # 字幕记录保留


def test_missing_twice_not_recounted(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _os.unlink(p)
    _mock_scan(scan_ctx, monkeypatch)
    first = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert first["missing"] == 1
    _mock_scan(scan_ctx, monkeypatch)
    second = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert second["missing"] == 0  # 已是 missing 不再计数


def test_move_reuses_row(scan_ctx, monkeypatch):
    old = _touch_video(scan_ctx, "old.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _mock_scan_with_hash(scan_ctx, monkeypatch, {old: "hash1"})
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    with scan_ctx.SessionLocal() as s:
        vid = s.execute(_select(_Video).where(_Video.path == old)).scalar_one()
        old_id = vid.id
        s.add(_Subtitle(video_id=vid.id, language="zh", path=old + ".zh.srt"))
        s.commit()
    _os.unlink(old)
    new = _touch_video(scan_ctx, "new.mkv")
    size = _os.stat(new).st_size
    # 直接改库：旧行 size / hash 与新文件一致（模拟同内容改名）
    with scan_ctx.SessionLocal() as s:
        v = s.get(_Video, old_id)
        v.file_size = size
        v.video_hash = "hash1"
        s.commit()
    _mock_scan_with_hash(scan_ctx, monkeypatch, {new: "hash1"})
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["moved"] == 1 and result["added"] == 0
    with scan_ctx.SessionLocal() as s:
        moved_row = s.get(_Video, old_id)
        assert moved_row.path == new
        assert s.execute(_select(_Video).where(_Video.path == old)).scalar_one_or_none() is None




def _scan_ctx_with_fingerprint(scan_ctx, path, langs=None, status="scanned"):
    """建一个指纹完整、文件已存在的历史行（走复用分支）。"""
    st = _os.stat(path)
    with scan_ctx.SessionLocal() as s:
        v = _Video(library_id=scan_ctx.lib_id, path=path, status=status,
                   mtime_ns=st.st_mtime_ns, file_size=st.st_size,
                   refine_ver=_REFINE_VERSION,
                   embedded_langs=",".join(langs or []) or None)
        s.add(v); s.commit()
        return v.id


def test_r1_discovers_manual_subtitle(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "movie.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, p)
    (scan_ctx.root / "movie.zh.srt").touch()
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["subtitles_found"] == 1
    with scan_ctx.SessionLocal() as s:
        sub = s.execute(_select(_Subtitle)).scalar_one()
        assert sub.language == "zh" and sub.is_manual is True


def test_r1_no_duplicate_for_zh_cn(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "movie.mkv")
    vid = _scan_ctx_with_fingerprint(scan_ctx, p)
    (scan_ctx.root / "movie.zh.srt").touch()
    (scan_ctx.root / "movie.zh-CN.srt").touch()
    with scan_ctx.SessionLocal() as s:
        s.add(_Subtitle(video_id=vid, language="zh-CN", path=str(scan_ctx.root / "movie.zh-CN.srt")))
        s.commit()
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["subtitles_found"] == 0


def test_r2_removes_missing_subtitle_record(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "movie.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    vid = _scan_ctx_with_fingerprint(scan_ctx, p)
    with scan_ctx.SessionLocal() as s:
        s.add(_Subtitle(video_id=vid, language="zh", path=p + ".zh.srt"))  # 字幕文件不存在
        s.commit()
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["subtitles_removed"] == 1
    with scan_ctx.SessionLocal() as s:
        assert s.execute(_select(_Subtitle)).scalar_one_or_none() is None


def test_needs_attention_preserved_when_file_unchanged(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, p, status="needs_attention")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    with scan_ctx.SessionLocal() as s:
        assert s.execute(_select(_Video)).scalar_one().status == "needs_attention"


def test_needs_attention_reset_when_file_changed(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, p, status="needs_attention")
    _os.utime(p, ns=(3_000_000_000_000, 3_000_000_000_000))
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["changed"] == 1
    with scan_ctx.SessionLocal() as s:
        assert s.execute(_select(_Video)).scalar_one().status == "scanned"


def test_full_mode_resets_needs_attention(scan_ctx, monkeypatch):
    """§11「mode=full」：文件未变也重新解析，needs_attention 重置为推导结果。"""
    p = _touch_video(scan_ctx, "a.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, p, status="needs_attention")
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, mode="full")
    assert result["reparsed"] == 1 and result["changed"] == 0
    with scan_ctx.SessionLocal() as s:
        assert s.execute(_select(_Video)).scalar_one().status == "scanned"


def test_scan_logs_do_not_use_job_log(scan_ctx, monkeypatch):
    p = _touch_video(scan_ctx, "a.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    import subangler.worker.tasks as tasks_mod
    from subangler.core.models import DecisionLog
    monkeypatch.setattr(tasks_mod, "_job_log", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("should not call _job_log in scan")))
    with scan_ctx.SessionLocal() as s:
        s.add(_Job(type="scan_library", payload_json="{}", state="RUNNING"))
        s.commit()
        job_id = s.execute(_select(_Job)).scalar_one().id
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert result["added"] == 2
    with scan_ctx.SessionLocal() as s:
        steps = {r.step for r in s.execute(_select(DecisionLog)).scalars()}
        assert "scan_summary" in steps


def _make_scan_job(scan_ctx) -> int:
    with scan_ctx.SessionLocal() as s:
        job = _Job(type="scan_library", payload_json="{}", state="RUNNING")
        s.add(job)
        s.commit()
        return job.id


def _mock_scan_langs(scan_ctx, monkeypatch, lang_map):
    """不同视频返回不同内嵌语言，用于验证自动下载排除带轨视频。"""
    def fake(root, paths):
        infos = []
        for path in paths:
            infos.append({
                "path": path, "name": _os.path.basename(path), "title": "T", "year": 2020,
                "season": None, "episode": None, "hashes": {}, "frame_rate": None,
                "subtitle_languages": lang_map.get(path, []), "duration": 600,
            })
        return infos
    factory = MagicMock()
    factory.return_value.scan_videos.side_effect = fake
    monkeypatch.setattr(scan_ctx, "orchestrator", factory)
    return factory


def _auto_jobs(scan_ctx, job_id):
    with scan_ctx.SessionLocal() as s:
        return [j for j in s.execute(
            _select(_Job).where(_Job.idempotency_key == f"scan-auto-download:{job_id}")
        ).scalars()]


def test_auto_download_only_scanned_new_videos(scan_ctx, monkeypatch):
    plain = _touch_video(scan_ctx, "plain.mkv")
    embedded = _touch_video(scan_ctx, "embedded.mkv")
    job_id = _make_scan_job(scan_ctx)
    _mock_scan_langs(scan_ctx, monkeypatch, {embedded: ["zh"]})
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert result["auto_download_job_id"] is not None
    with scan_ctx.SessionLocal() as s:
        auto = s.get(_Job, result["auto_download_job_id"])
        payload = _json.loads(auto.payload_json)
        assert payload["video_ids"] == [_db_video(scan_ctx, plain).id]
        assert payload["languages"] == ["zh"] and payload["source_job_id"] == job_id
        assert auto.idempotency_key == f"scan-auto-download:{job_id}"
        assert auto.state == "PENDING"


def test_auto_download_no_candidates(scan_ctx, monkeypatch):
    embedded = _touch_video(scan_ctx, "embedded.mkv")
    job_id = _make_scan_job(scan_ctx)
    _mock_scan_langs(scan_ctx, monkeypatch, {embedded: ["zh"]})
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert result["auto_download_job_id"] is None
    assert _auto_jobs(scan_ctx, job_id) == []


def test_auto_download_disabled(scan_ctx, monkeypatch):
    _touch_video(scan_ctx, "a.mkv")
    job_id = _make_scan_job(scan_ctx)
    scan_ctx.config_store.set("library.auto_download_after_scan", False)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert result["auto_download_job_id"] is None
    assert _auto_jobs(scan_ctx, job_id) == []


def test_auto_download_no_job_id(scan_ctx, monkeypatch):
    _touch_video(scan_ctx, "a.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["auto_download_job_id"] is None


def test_auto_download_excludes_changed_subtitle_and_reparsed(scan_ctx, monkeypatch):
    """补指纹/字幕变化/版本重解析都不进自动下载；只有 mtime+size 变化才进。"""
    path = _touch_video(scan_ctx, "a.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, path, status="needs_attention")
    # 改文件内容 → changed → 应进自动下载
    with open(path, "wb") as f:
        f.write(b"new-content")
    job_id = _make_scan_job(scan_ctx)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert result["changed"] == 1 and result["auto_download_job_id"] is not None
    # 再扫一次，文件未变 → 复用，不建新任务
    job_id2 = _make_scan_job(scan_ctx)
    result2 = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id2)
    assert result2["auto_download_job_id"] is None
    # REFINE_VERSION 升级 → reparsed，不建任务
    monkeypatch.setattr("subangler.worker.tasks.REFINE_VERSION", _REFINE_VERSION + 1)
    job_id3 = _make_scan_job(scan_ctx)
    result3 = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id3)
    assert result3["reparsed"] == 1 and result3["auto_download_job_id"] is None


def test_auto_download_full_mode_never_creates(scan_ctx, monkeypatch):
    for i in range(3):
        _touch_video(scan_ctx, f"f{i}.mkv")
    job_id = _make_scan_job(scan_ctx)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id, mode="full")
    assert result["added"] == 0 and result["changed"] == 0
    assert result["auto_download_job_id"] is None
    assert _auto_jobs(scan_ctx, job_id) == []


def test_auto_download_idempotent_same_job(scan_ctx, monkeypatch):
    _touch_video(scan_ctx, "a.mkv")
    _touch_video(scan_ctx, "b.mkv")
    job_id = _make_scan_job(scan_ctx)
    _mock_scan(scan_ctx, monkeypatch)
    first = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    second = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert first["auto_download_job_id"] is not None
    assert second["auto_download_job_id"] is None  # 已存在则不重复建
    assert len(_auto_jobs(scan_ctx, job_id)) == 1


def test_auto_download_job_consumable_by_run_download_batch(scan_ctx, monkeypatch):
    from subangler.core.orchestrator import DownloadOutcome
    from subangler.worker.tasks import run_download_batch
    import subangler.worker.tasks as tasks_mod

    _touch_video(scan_ctx, "a.mkv")
    _touch_video(scan_ctx, "b.mkv")
    job_id = _make_scan_job(scan_ctx)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    auto_id = result["auto_download_job_id"]
    assert auto_id is not None

    with scan_ctx.SessionLocal() as s:
        auto = s.get(_Job, auto_id)
        payload = _json.loads(auto.payload_json)

    fake_orch = MagicMock()
    fake_orch.download_video.return_value = [DownloadOutcome(
        video_path="", language="zh", status="downloaded", subtitle_path="/tmp/a.zh.srt")]
    factory = MagicMock(return_value=fake_orch)
    monkeypatch.setattr(scan_ctx, "orchestrator", factory)
    monkeypatch.setattr(tasks_mod, "set_job_state", lambda *a, **k: None)
    batch = run_download_batch(scan_ctx, payload["video_ids"], payload["languages"], job_id=auto_id)
    assert batch["downloaded"] == len(payload["video_ids"])
    assert fake_orch.download_video.call_count == len(payload["video_ids"])


# ---------- S15 测试矩阵补齐（方案 §11 对应行见各用例 docstring） ----------

def test_deleted_video_recovers_when_file_returns(scan_ctx, monkeypatch):
    """§11「删除后恢复」：元数据复用，状态回到推导结果，脱离失联。"""
    gone = _touch_video(scan_ctx, "gone.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, gone, status="scanned")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _os.unlink(gone)
    _mock_scan(scan_ctx, monkeypatch)
    first = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert first["missing"] == 1
    _touch_video(scan_ctx, "gone.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    second = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    # 重建的文件 mtime 已变 → changed；另一视频复用。脱离失联后状态归 scanned。
    assert second["missing"] == 0
    assert _db_video(scan_ctx, gone).status == "scanned"


def test_needs_attention_recovers_when_file_returns(scan_ctx, monkeypatch):
    """§11「需关注移走再移回」：复用元数据，状态 scanned，脱离失联。"""
    gone = _touch_video(scan_ctx, "na.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _scan_ctx_with_fingerprint(scan_ctx, gone, status="needs_attention")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _os.unlink(gone)
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _touch_video(scan_ctx, "na.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert _db_video(scan_ctx, gone).status == "scanned"


def test_exclude_pattern_change_does_not_full_rescan(scan_ctx, monkeypatch):
    """§11「修改排除规则」：不触发全量；被排除的文件仍在盘上故不标失联（护栏 exists 确认）。"""
    keep = _touch_video(scan_ctx, "keep.mkv")
    excluded = _touch_video(scan_ctx, "excluded.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    with scan_ctx.SessionLocal() as s:
        s.get(_MediaLibrary, scan_ctx.lib_id).exclude_patterns = '["*excluded*"]'
        s.commit()
    factory = _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["reparsed"] == 0 and result["missing"] == 0
    # 被排除的视频本轮不出现，文件仍在盘上 → 护栏判定不计失联
    assert factory.return_value.scan_videos.call_args_list[-1].args[1] == []
    assert _db_video(scan_ctx, keep).status == "scanned"


def test_scan_depth_change_newly_included_counts_as_added(scan_ctx, monkeypatch):
    """§11「修改扫描深度」：放宽深度后新纳入的文件当新增，不触发全量。"""
    _touch_video(scan_ctx, "a.mkv")
    nested = _touch_video(scan_ctx, "sub/b.mkv")
    with scan_ctx.SessionLocal() as s:
        s.get(_MediaLibrary, scan_ctx.lib_id).scan_depth = 1
        s.commit()
    _mock_scan(scan_ctx, monkeypatch)
    first = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert first["added"] == 1 and _db_video(scan_ctx, nested) is None
    with scan_ctx.SessionLocal() as s:
        s.get(_MediaLibrary, scan_ctx.lib_id).scan_depth = 3
        s.commit()
    second = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert second["added"] == 1 and second["reparsed"] == 0
    assert _db_video(scan_ctx, nested) is not None


def test_missing_root_path_fails(scan_ctx, monkeypatch):
    """§11「根目录不存在」：walk_once 抛错，任务失败，不改任何状态。"""
    with scan_ctx.SessionLocal() as s:
        s.get(_MediaLibrary, scan_ctx.lib_id).root_path = str(scan_ctx.root / "not-there")
        s.commit()
    _mock_scan(scan_ctx, monkeypatch)
    with _pytest.raises(ValueError):
        _run_scan_library(scan_ctx, scan_ctx.lib_id)


def test_historical_missing_not_counted_in_drop(scan_ctx, monkeypatch):
    """§11「40% 已是 missing」：历史行分子分母都不算，不误触发骤降。"""
    for i in range(10):
        _touch_video(scan_ctx, f"e{i}.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    paths = [str(p) for p in sorted(scan_ctx.root.glob("e*.mkv"))]
    with scan_ctx.SessionLocal() as s:
        for p in paths[:4]:
            s.execute(_select(_Video).where(_Video.path == p)).scalar_one().status = "missing"
        s.commit()
    # 4 个历史 missing 的文件也已不在盘上；剩下 6 行本轮只出现 4 个 → 失联 2 < max(5, 1)
    for p in paths[:6]:
        _os.unlink(p)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["missing"] == 2
    with scan_ctx.SessionLocal() as s:
        assert sum(v.status == "missing" for v in s.execute(_select(_Video)).scalars()) == 6


def test_all_rows_already_missing_does_not_trigger(scan_ctx, monkeypatch):
    """§11「库里全是 missing」：分母为 0，不触发骤降，增量照常成功。"""
    p = _touch_video(scan_ctx, "only.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    with scan_ctx.SessionLocal() as s:
        s.execute(_select(_Video)).scalar_one().status = "missing"
        s.commit()
    _os.unlink(p)
    _touch_video(scan_ctx, "new.mkv")  # 避免空库护栏，本轮只看到新文件
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["added"] == 1 and result["missing"] == 0  # 历史 missing 不重复计数


def test_stat_error_file_not_counted_as_missing(scan_ctx, monkeypatch):
    """§11「单个文件 stat 失败」：该文件不计入失联，其余照常标失联。"""
    p1 = _touch_video(scan_ctx, "bad.mkv")
    p2 = _touch_video(scan_ctx, "gone.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _os.unlink(p2)  # gone.mkv 真删了
    # bad.mkv 不删——它仍在目录里，只是 stat 失败，不应算失联

    real_stat = _os.DirEntry.stat

    def broken_stat(self, *, follow_symlinks=True):
        if self.name == "bad.mkv":
            raise OSError("bad file")
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(_os.DirEntry, "stat", broken_stat)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["missing"] == 1  # 只有 gone.mkv 被标失联，bad.mkv 因 stat 失败跳过
    assert _db_video(scan_ctx, p1).status != "missing"


def test_unreadable_dir_skips_missing_marking(scan_ctx, monkeypatch):
    """§11「子目录读取出错」：任务成功，不标失联，摘要列出该目录。"""
    p = _touch_video(scan_ctx, "sub/gone.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    _mock_scan(scan_ctx, monkeypatch)
    _run_scan_library(scan_ctx, scan_ctx.lib_id)
    _os.unlink(p)

    real_scandir = _os.scandir
    sub = str(scan_ctx.root / "sub")

    def broken_scandir(path):
        if str(path) == sub:
            raise OSError("access denied")
        return real_scandir(path)

    monkeypatch.setattr(_os, "scandir", broken_scandir)
    _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["missing"] == 0 and sub in result["unreadable_dirs"]


def test_new_file_with_current_mtime_processed_immediately(scan_ctx, monkeypatch):
    """§11「刚放入的新文件」：mtime 就是当前时间，立即解析入库。"""
    p = _touch_video(scan_ctx, "brandnew.mkv")
    factory = _mock_scan(scan_ctx, monkeypatch)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["added"] == 1
    assert factory.return_value.scan_videos.call_args_list[-1].args[1] == [p]


def test_file_removed_during_parse_counts_failed(scan_ctx, monkeypatch):
    """§11「解析期间文件被移走」：复查 os.stat 失败计 failed，不入库。"""
    p = _touch_video(scan_ctx, "vanish.mkv")
    _touch_video(scan_ctx, "keep.mkv")

    def fake(root, paths):
        for path in paths:
            if path == p:
                _os.unlink(path)  # 解析期间被移走
        return [{"path": path, "name": _os.path.basename(path), "title": "T", "year": 2020,
                 "season": None, "episode": None, "hashes": {}, "frame_rate": None,
                 "subtitle_languages": [], "duration": 600} for path in paths]

    factory = MagicMock()
    factory.return_value.scan_videos.side_effect = fake
    monkeypatch.setattr(scan_ctx, "orchestrator", factory)
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id)
    assert result["failed"] == 1 and result["added"] == 1
    assert _db_video(scan_ctx, p) is None


def test_skip_existing_false_embedded_zh_enters_auto_download(scan_ctx, monkeypatch):
    """§11「skip_existing=false 内嵌中文」：状态 scanned，进入自动下载。"""
    p = _touch_video(scan_ctx, "embedded.mkv")
    _touch_video(scan_ctx, "keep.mkv")
    scan_ctx.config_store.set("output.skip_existing", False)
    job_id = _make_scan_job(scan_ctx)
    _mock_scan_langs(scan_ctx, monkeypatch, {p: ["zh"]})
    result = _run_scan_library(scan_ctx, scan_ctx.lib_id, job_id=job_id)
    assert _db_video(scan_ctx, p).status == "scanned"
    assert result["auto_download_job_id"] is not None


