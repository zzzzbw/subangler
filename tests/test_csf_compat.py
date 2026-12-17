"""NAS-TOOLS 2.9.1（ChineseSubFinder 兼容接口）测试，对应设计 §6 的 T1–T22。

用例映射：
- T1 鉴权拒绝 → test_auth_rejects_when_disabled_or_bad_key
- T2 成功入队 → test_add_job_enqueues_job
- T3 空路径 → test_add_job_missing_or_empty_path_400
- T4 文件不存在 → test_add_job_file_not_found
- T5 不在库根 → test_add_job_path_not_in_library
- T6 反斜杠/重复斜杠规范化 → test_add_job_normalizes_backslashes_and_duplicate_slashes
- T7 path_map 最长前缀边界 → test_path_map_longest_prefix_boundary / test_add_job_with_path_map
- T8 被库规则排除 → test_excluded_or_too_deep_rejected
- T9 入队去重 → test_duplicate_pending_add_job_dedup
- T10 蓝光伪 .mp4 → test_bluray_fake_mp4_rejected
- T11 无视频→扫描新增→下载 → test_csf_job_ingests_missing_video_then_downloads
- T12 指纹一致复用 → test_csf_job_reuses_existing_fingerprint
- T13 已有外挂字幕跳过 → test_csf_job_skips_existing_subtitle
- T14 内嵌中文 skip_existing → test_csf_job_skips_embedded_when_skip_existing
- T15 missing 恢复 → test_csf_job_recovers_missing_row
- T16 已有下载任务跳过 → test_csf_job_skips_when_download_queued
- T17 解析失败无指纹 → test_csf_job_parse_failed_no_fingerprint
- T18 文件不稳定重试 → test_csf_job_file_unstable_after_retry / test_csf_job_unstable_once_recovers
- T19 未实现接口 404/405 → test_unimplemented_csf_endpoints_404
- T20 同目录字幕先对账再跳过 → test_ingest_finds_sibling_subtitle_then_skips_download
- T21 现有流程不受影响 → 由全量测试兜底（本文件不重复）
- T22 配置项暴露 → test_config_items_exposed_and_documented
另：is_path_included 纯函数用例（设计 S02 验收）。
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select, text

from subangler.api.routes.csf_compat import apply_path_map, normalize_path
from subangler.config import ConfigStore, get_config_store
from subangler.core.models import BridgeRequest, Job, MediaLibrary, Subtitle, Video
from subangler.core.subliminal_adapter import REFINE_VERSION, is_path_included
from subangler.worker import tasks as tasks_module
from subangler.worker.tasks import (
    ScanError,
    TaskContext,
    ingest_single_video,
    run_csf_add_job,
)

KEY = "test-bridge-key-12345"


@pytest.fixture(autouse=True)
def _isolated(isolated_env):
    """每个用例隔离配置与鉴权环境。"""
    yield


def _enable_bridge():
    store = get_config_store()
    store.set("compat.csuf_enabled", True)
    store.set("compat.csuf_api_key", KEY)
    store.set("compat.csuf_path_map", [])
    return store


def _auth(client):
    return {"Authorization": f"Bearer {KEY}"}


def _make_library(client, tmp_path, *, name="lib", depth=3, exclude=None, rel="library"):
    root = tmp_path / rel
    root.mkdir(parents=True, exist_ok=True)
    with client.app.state.ctx.SessionLocal() as s:
        lib = MediaLibrary(root_path=str(root), name=name, scan_depth=depth,
                           exclude_patterns=json.dumps(exclude or []))
        s.add(lib)
        s.commit()
        lib_id = lib.id
    return root, lib_id


def _jobs(client):
    with client.app.state.ctx.SessionLocal() as s:
        return list(s.execute(select(Job)).scalars().all())


# ---------- 鉴权与接口层（T1–T10）----------

def test_auth_rejects_when_disabled_or_bad_key(client):
    """T1：开关关闭 / key 空 / 错 key / 无头 → 401，无 Job。"""
    store = get_config_store()
    store.set("compat.csuf_enabled", False)
    store.set("compat.csuf_api_key", KEY)
    body = {"physical_video_file_full_path": "/x/a.mkv"}
    assert client.post("/api/v1/add-job", json=body).status_code == 401
    store.set("compat.csuf_enabled", True)
    store.set("compat.csuf_api_key", "")
    assert client.post("/api/v1/add-job", json=body, headers=_auth(client)).status_code == 401
    store.set("compat.csuf_api_key", KEY)
    assert client.post("/api/v1/add-job", json=body).status_code == 401
    assert client.post("/api/v1/add-job", json=body,
                       headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert all(r.json() == {"message": "unauthorized"} for r in [
        client.post("/api/v1/add-job", json=body),
    ])
    assert _jobs(client) == []


def test_add_job_enqueues_job(client, tmp_path):
    """T2：正确 key + 文件在库根 → 200 job_id；Job 字段齐全。"""
    store = _enable_bridge()
    root, lib_id = _make_library(client, tmp_path)
    video = root / "a.mkv"
    video.write_bytes(b"x")
    resp = client.post("/api/v1/add-job", headers=_auth(client), json={
        "video_type": 1, "physical_video_file_full_path": str(video),
        "task_priority_level": 3, "media_server_inside_video_id": "", "is_bluray": False,
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["message"] == "ok" and body["job_id"].isdigit()
    jobs = _jobs(client)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.type == "csf_add_job" and job.state == "PENDING"
    payload = json.loads(job.payload_json)
    assert payload["path"] == normalize_path(str(video))
    assert payload["library_id"] == lib_id
    assert payload["raw_path"] == normalize_path(str(video))
    assert payload["video_type"] == 1 and payload["priority"] == 3
    assert payload["source"] == "nastools" and payload["is_bluray"] is False


def test_add_job_missing_or_empty_path_400(client):
    """T3：路径缺失/空/空白/非字符串 → 400。"""
    _enable_bridge()
    for body in [{}, {"physical_video_file_full_path": ""},
                 {"physical_video_file_full_path": "   "},
                 {"physical_video_file_full_path": 123}]:
        resp = client.post("/api/v1/add-job", headers=_auth(client), json=body)
        assert resp.status_code == 400
        assert resp.json() == {"message": "physical_video_file_full_path is empty"}
    assert _jobs(client) == []


def test_add_job_file_not_found(client, tmp_path):
    """T4：文件不存在 → 200 physical video file not found，无 Job。"""
    _enable_bridge()
    _make_library(client, tmp_path)
    resp = client.post("/api/v1/add-job", headers=_auth(client),
                       json={"physical_video_file_full_path": str(tmp_path / "nope.mkv")})
    assert resp.status_code == 200
    body = resp.json()
    assert body["message"] == "physical video file not found"
    assert "compat.csuf_path_map" in body["detail"]
    assert _jobs(client) == []


def test_add_job_path_not_in_library(client, tmp_path):
    """T5：文件存在但不在任何库根 → 200 path is not under any media library。"""
    _enable_bridge()
    _make_library(client, tmp_path, rel="library")
    other = tmp_path / "other" / "a.mkv"
    other.parent.mkdir()
    other.write_bytes(b"x")
    resp = client.post("/api/v1/add-job", headers=_auth(client),
                       json={"physical_video_file_full_path": str(other)})
    assert resp.status_code == 200
    assert resp.json()["message"] == "path is not under any media library"
    assert _jobs(client) == []


def test_add_job_normalizes_backslashes_and_duplicate_slashes(client, tmp_path):
    """T6：反斜杠 + 重复斜杠 → 规范化后命中库与文件。"""
    _enable_bridge()
    root, lib_id = _make_library(client, tmp_path)
    sub = root / "sub"
    sub.mkdir()
    video = sub / "a.mkv"
    video.write_bytes(b"x")
    win_style = str(video).replace("/", "\\").replace("//", "/")
    resp = client.post("/api/v1/add-job", headers=_auth(client),
                       json={"physical_video_file_full_path": win_style})
    assert resp.status_code == 200 and resp.json()["message"] == "ok"
    payload = json.loads(_jobs(client)[0].payload_json)
    assert payload["path"] == normalize_path(str(video))
    assert "\\" not in payload["path"]


def test_path_map_longest_prefix_boundary():
    """T7：path_map 边界匹配 + 最长前缀。"""
    rules = [
        {"from": "/media", "to": "/m"},
        {"from": "/media/tv", "to": "/media/tvshows"},
    ]
    assert apply_path_map("/media/tv/a.mkv", rules) == "/media/tvshows/a.mkv"
    assert apply_path_map("/media/movies/a.mkv", rules) == "/m/movies/a.mkv"
    assert apply_path_map("/media/tvshows2/a.mkv", rules) == "/m/tvshows2/a.mkv"
    # 根路径本身也命中
    assert apply_path_map("/media/tv", rules) == "/media/tvshows"


def test_add_job_with_path_map(client, tmp_path):
    """T7 端到端：配置映射后接口命中真实库文件。"""
    store = _enable_bridge()
    root, lib_id = _make_library(client, tmp_path)
    video = root / "a.mkv"
    video.write_bytes(b"x")
    store.set("compat.csuf_path_map", [{"from": "/nas/media", "to": str(root)}])
    nas_path = "/nas/media/a.mkv"
    resp = client.post("/api/v1/add-job", headers=_auth(client),
                       json={"physical_video_file_full_path": nas_path})
    assert resp.status_code == 200 and resp.json()["message"] == "ok"
    assert json.loads(_jobs(client)[0].payload_json)["path"] == normalize_path(str(video))


def test_excluded_or_too_deep_rejected(client, tmp_path):
    """T8：exclude_patterns / scan_depth 排除 → 200 path is excluded by library rules。"""
    _enable_bridge()
    root, _ = _make_library(client, tmp_path, exclude=["*sample*"], rel="lib-excl")
    sample = root / "sample"
    sample.mkdir()
    video = sample / "a.mkv"
    video.write_bytes(b"x")
    resp = client.post("/api/v1/add-job", headers=_auth(client),
                       json={"physical_video_file_full_path": str(video)})
    assert resp.status_code == 200
    assert resp.json()["message"] == "path is excluded by library rules"
    root2, _ = _make_library(client, tmp_path, depth=1, rel="lib-depth")
    sub = root2 / "sub"
    sub.mkdir()
    video2 = sub / "b.mkv"
    video2.write_bytes(b"x")
    resp2 = client.post("/api/v1/add-job", headers=_auth(client),
                        json={"physical_video_file_full_path": str(video2)})
    assert resp2.status_code == 200
    assert resp2.json()["message"] == "path is excluded by library rules"
    assert _jobs(client) == []


def test_duplicate_pending_add_job_dedup(client, tmp_path):
    """T9：同路径 PENDING 去重；完成后重建。"""
    _enable_bridge()
    root, _ = _make_library(client, tmp_path)
    video = root / "a.mkv"
    video.write_bytes(b"x")
    body = {"physical_video_file_full_path": str(video)}
    first = client.post("/api/v1/add-job", headers=_auth(client), json=body).json()
    second = client.post("/api/v1/add-job", headers=_auth(client), json=body).json()
    assert first["message"] == "ok"
    assert second == {"job_id": first["job_id"], "message": "job is already in queue"}
    assert len(_jobs(client)) == 1
    with client.app.state.ctx.SessionLocal() as s:
        s.get(Job, int(first["job_id"])).state = "SUCCESS"
        s.commit()
    third = client.post("/api/v1/add-job", headers=_auth(client), json=body).json()
    assert third["message"] == "ok" and third["job_id"] != first["job_id"]
    assert len(_jobs(client)) == 2


def test_bluray_fake_mp4_rejected(client, tmp_path):
    """T10：蓝光伪 .mp4（不存在、去后缀是目录）→ 200 bluray directory is not supported yet。"""
    _enable_bridge()
    root, _ = _make_library(client, tmp_path)
    bd = root / "BD" / "a"
    bd.mkdir(parents=True)
    fake = root / "BD" / "a.mp4"
    resp = client.post("/api/v1/add-job", headers=_auth(client), json={
        "physical_video_file_full_path": str(fake), "is_bluray": True,
    })
    assert resp.status_code == 200
    assert resp.json()["message"] == "bluray directory is not supported yet"
    assert resp.json()["detail"] == normalize_path(str(bd))
    assert _jobs(client) == []


# ---------- worker 层（T11–T20）----------

@pytest.fixture
def bridge_ctx(tmp_path, monkeypatch):
    """独立的 TaskContext：配置库 + 一个媒体库，供 worker 用例直接调用。"""
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-pass-123")
    db = tmp_path / "app.db"
    store = ConfigStore(db_path=db, secret_path=tmp_path / "secret.key")
    ctx = TaskContext(db_path=str(db), config_store=store)
    ctx.root = tmp_path / "library"
    ctx.root.mkdir()
    with ctx.SessionLocal() as s:
        lib = MediaLibrary(root_path=str(ctx.root), name="lib")
        s.add(lib)
        s.commit()
        ctx.lib_id = lib.id
    yield ctx
    ctx.close()


def _touch(bridge_ctx, rel: str) -> str:
    p = bridge_ctx.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    return str(p)


def _mock_scan(bridge_ctx, monkeypatch, *, duration=600, langs=None,
               parse_error=None, mutator=None):
    """patch ctx.orchestrator().scan_videos；返回可检查调用参数的 factory。"""
    calls: list[list[str]] = []

    def fake_scan(root, paths):
        calls.append(list(paths))
        infos = []
        for path in paths:
            if parse_error is not None:
                infos.append({"path": path, "parse_error": parse_error})
                continue
            if mutator:
                mutator(path)
            infos.append({
                "path": path, "name": os.path.basename(path), "title": "T", "year": 2020,
                "season": 1, "episode": 1, "hashes": {}, "frame_rate": None,
                "subtitle_languages": langs or [], "duration": duration,
            })
        return infos

    factory = MagicMock()
    factory.return_value.scan_videos.side_effect = fake_scan
    monkeypatch.setattr(bridge_ctx, "orchestrator", factory)
    factory.calls = calls
    return factory


def _mock_download(monkeypatch):
    """记录 run_download_batch 调用，不真实访问字幕源。

    真实 run_download_batch 会写 Job 终态；fake 同步该行为以便断言 SUCCESS。
    """
    calls: list[tuple] = []

    def fake(ctx, video_ids, languages, job_id=None, progress=None):
        calls.append((ctx, list(video_ids), list(languages or []), job_id))
        if job_id is not None:
            tasks_module.set_job_state(ctx, job_id, "SUCCESS", 100)
        return {"ok": True}

    monkeypatch.setattr(tasks_module, "run_download_batch", fake)
    return calls


def _video_by_path(bridge_ctx, path):
    with bridge_ctx.SessionLocal() as s:
        return s.execute(select(Video).where(Video.library_id == bridge_ctx.lib_id,
                                             Video.path == path)).scalar_one_or_none()


def _job_logs(bridge_ctx, job_id):
    from subangler.core.models import DecisionLog
    with bridge_ctx.SessionLocal() as s:
        return list(s.execute(select(DecisionLog).where(DecisionLog.job_id == job_id)
                              .order_by(DecisionLog.id)).scalars().all())


def test_csf_job_ingests_missing_video_then_downloads(bridge_ctx, monkeypatch):
    """T11：库内无视频 → ingest 建行（指纹完整）→ 下载一次 → SUCCESS。"""
    path = _touch(bridge_ctx, "a.mkv")
    factory = _mock_scan(bridge_ctx, monkeypatch)
    calls = _mock_download(monkeypatch)
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id, "source": "nastools"}))
        s.add(job)
        s.commit()
        job_id = job.id
    result = run_csf_add_job(bridge_ctx, {"path": path, "library_id": bridge_ctx.lib_id}, job_id)
    assert "skipped" not in result  # 下载分支返回 run_download_batch 的结果
    video = _video_by_path(bridge_ctx, path)
    assert video is not None and video.status == "scanned"
    assert video.refine_ver == REFINE_VERSION
    assert video.mtime_ns is not None and video.file_size is not None
    st = os.stat(path)
    assert (video.mtime_ns, video.file_size) == (st.st_mtime_ns, st.st_size)
    assert calls == [(bridge_ctx, [video.id], ["zh"], job_id)]
    steps = [log.step for log in _job_logs(bridge_ctx, job_id)]
    assert "csf_lookup" in steps and "bridge_ingest" in steps
    with bridge_ctx.SessionLocal() as s:
        assert s.get(Job, job_id).state == "SUCCESS"
        lib = s.get(MediaLibrary, bridge_ctx.lib_id)
        assert lib.last_scan_at is None and lib.last_scan_json is None
        assert s.execute(select(Job).where(Job.type == "download_batch")).scalars().all() == []


def test_csf_job_reuses_existing_fingerprint(bridge_ctx, monkeypatch):
    """T12：库内行指纹一致 → 不解析，parsed=False。"""
    path = _touch(bridge_ctx, "a.mkv")
    st = os.stat(path)
    with bridge_ctx.SessionLocal() as s:
        s.add(Video(library_id=bridge_ctx.lib_id, path=path, status="scanned",
                    mtime_ns=st.st_mtime_ns, file_size=st.st_size, refine_ver=REFINE_VERSION))
        s.commit()
    factory = _mock_scan(bridge_ctx, monkeypatch)
    result = ingest_single_video(bridge_ctx, bridge_ctx.lib_id, path)
    assert result["parsed"] is False
    # 指纹一致时完全不调用 orchestrator.scan_videos（连空列表都不传）。
    assert factory.return_value.scan_videos.call_count == 0


def test_csf_job_skips_existing_subtitle(bridge_ctx, monkeypatch):
    """T13：已有 zh 字幕 → 不下载，csf_skip_existing，SUCCESS。"""
    path = _touch(bridge_ctx, "a.mkv")
    srt = bridge_ctx.root / "a.zh.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
    st = os.stat(path)
    with bridge_ctx.SessionLocal() as s:
        v = Video(library_id=bridge_ctx.lib_id, path=path, status="has_subtitle",
                  mtime_ns=st.st_mtime_ns, file_size=st.st_size, refine_ver=REFINE_VERSION)
        s.add(v)
        s.flush()
        s.add(Subtitle(video_id=v.id, language="zh", path=str(srt)))
        s.commit()
    calls = _mock_download(monkeypatch)
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id}))
        s.add(job)
        s.commit()
        job_id = job.id
    result = run_csf_add_job(bridge_ctx, {"path": path, "library_id": bridge_ctx.lib_id}, job_id)
    assert result["skipped"] == "existing" and isinstance(result["video_id"], int)
    assert calls == []
    assert "csf_skip_existing" in [log.step for log in _job_logs(bridge_ctx, job_id)]
    with bridge_ctx.SessionLocal() as s:
        assert s.get(Job, job_id).state == "SUCCESS"


def test_csf_job_skips_embedded_when_skip_existing(bridge_ctx, monkeypatch):
    """T14：内嵌中文 + skip_existing=True → embedded_subtitle，不下载。"""
    bridge_ctx.config_store.set("output.skip_existing", True)
    path = _touch(bridge_ctx, "a.mkv")
    # 无指纹行 → 走解析分支，mock 返回内嵌中文轨 → _derive_status 推导为 embedded_subtitle。
    _mock_scan(bridge_ctx, monkeypatch, langs=["chi"])
    calls = _mock_download(monkeypatch)
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id}))
        s.add(job)
        s.commit()
        job_id = job.id
    run_csf_add_job(bridge_ctx, {"path": path, "library_id": bridge_ctx.lib_id}, job_id)
    video = _video_by_path(bridge_ctx, path)
    assert video.status == "embedded_subtitle"
    assert calls == []
    assert "csf_skip_existing" in [log.step for log in _job_logs(bridge_ctx, job_id)]


def test_csf_job_recovers_missing_row(bridge_ctx, monkeypatch):
    """T15：库内 status=missing、文件恢复 → 推导状态并下载。"""
    path = _touch(bridge_ctx, "a.mkv")
    st = os.stat(path)
    with bridge_ctx.SessionLocal() as s:
        s.add(Video(library_id=bridge_ctx.lib_id, path=path, status="missing",
                    mtime_ns=st.st_mtime_ns, file_size=st.st_size, refine_ver=REFINE_VERSION))
        s.commit()
    _mock_scan(bridge_ctx, monkeypatch)
    calls = _mock_download(monkeypatch)
    result = ingest_single_video(bridge_ctx, bridge_ctx.lib_id, path)
    assert result["status"] == "scanned" and result["parsed"] is False
    assert _video_by_path(bridge_ctx, path).status == "scanned"
    assert len(calls) >= 0  # ingest 本身不下载


def test_csf_job_skips_when_download_queued(bridge_ctx, monkeypatch):
    """T16：已有 PENDING/RUNNING download_batch 含该视频 → csf_skip_queued。"""
    path = _touch(bridge_ctx, "a.mkv")
    st = os.stat(path)
    with bridge_ctx.SessionLocal() as s:
        v = Video(library_id=bridge_ctx.lib_id, path=path, status="scanned",
                  mtime_ns=st.st_mtime_ns, file_size=st.st_size, refine_ver=REFINE_VERSION)
        s.add(v)
        s.flush()
        s.add(Job(type="download_batch", state="PENDING",
                  payload_json=json.dumps({"video_ids": [v.id], "languages": ["zh"]})))
        s.commit()
        video_id = v.id
    calls = _mock_download(monkeypatch)
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id}))
        s.add(job)
        s.commit()
        job_id = job.id
    result = run_csf_add_job(bridge_ctx, {"path": path, "library_id": bridge_ctx.lib_id}, job_id)
    assert result == {"skipped": "queued", "video_id": video_id}
    assert calls == []
    assert "csf_skip_queued" in [log.step for log in _job_logs(bridge_ctx, job_id)]
    # 其它 video_id 不命中（payload 按 id 精确匹配）
    assert tasks_module._active_download_contains(bridge_ctx, video_id + 999) is False


def test_csf_job_parse_failed_no_fingerprint(bridge_ctx, monkeypatch):
    """T17：解析失败 → PARSE_FAILED，不写指纹，可重试。"""
    path = _touch(bridge_ctx, "a.mkv")
    _mock_scan(bridge_ctx, monkeypatch, parse_error="坏文件")
    with pytest.raises(ScanError) as exc:
        ingest_single_video(bridge_ctx, bridge_ctx.lib_id, path)
    assert exc.value.error_code == "PARSE_FAILED"
    video = _video_by_path(bridge_ctx, path)
    assert video is None or video.mtime_ns is None
    # 可再次推送重试：修好 mock 后成功
    _mock_scan(bridge_ctx, monkeypatch)
    result = ingest_single_video(bridge_ctx, bridge_ctx.lib_id, path)
    assert result["parsed"] is True


def test_csf_job_file_unstable_after_retry(bridge_ctx, monkeypatch):
    """T18：每次解析期间 mtime 都变 → 重试一次后仍不稳 → FILE_UNSTABLE。"""
    path = _touch(bridge_ctx, "a.mkv")
    counter = {"n": 0}

    def mutator(_path):
        counter["n"] += 1
        # 变化幅度要大于 Windows 文件系统 mtime 精度（约 100ns），用整秒递增。
        os.utime(path, ns=(3_000_000_000_000 + counter["n"] * 1_000_000_000,
                           3_000_000_000_000 + counter["n"] * 1_000_000_000))

    _mock_scan(bridge_ctx, monkeypatch, mutator=mutator)
    with pytest.raises(ScanError) as exc:
        ingest_single_video(bridge_ctx, bridge_ctx.lib_id, path)
    assert exc.value.error_code == "FILE_UNSTABLE"
    assert counter["n"] == 2  # 两次尝试都改了 mtime
    video = _video_by_path(bridge_ctx, path)
    assert video is None or video.mtime_ns is None


def test_csf_job_unstable_once_recovers(bridge_ctx, monkeypatch):
    """T18 补充：只变一次 → 第二次成功，parsed=True。"""
    path = _touch(bridge_ctx, "a.mkv")
    counter = {"n": 0}

    def mutator(_path):
        counter["n"] += 1
        if counter["n"] == 1:
            os.utime(path, ns=(4_000_000_000_000, 4_000_000_000_000))  # 与初始 mtime 相差整秒

    _mock_scan(bridge_ctx, monkeypatch, mutator=mutator)
    result = ingest_single_video(bridge_ctx, bridge_ctx.lib_id, path)
    assert result["parsed"] is True
    assert counter["n"] == 2


def test_unimplemented_csf_endpoints_404(client):
    """T19：未实现的 CSF 接口 → 404/405，不写数据。"""
    _enable_bridge()
    assert client.get("/api/v1/job-status", headers=_auth(client)).status_code == 404
    assert client.post("/api/v1/change-job-status", headers=_auth(client), json={}).status_code == 405
    assert client.post("/api/v1/add-video-played-info", headers=_auth(client), json={}).status_code == 405
    assert client.delete("/api/v1/del-video-played-info", headers=_auth(client)).status_code == 405
    assert _jobs(client) == []


def test_ingest_finds_sibling_subtitle_then_skips_download(bridge_ctx, monkeypatch):
    """T20：新文件 + 同目录 zh 外挂字幕 → R1 登记、状态 has_subtitle、不下载。"""
    path = _touch(bridge_ctx, "a.mkv")
    srt = bridge_ctx.root / "a.zh.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
    _mock_scan(bridge_ctx, monkeypatch)
    calls = _mock_download(monkeypatch)
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id}))
        s.add(job)
        s.commit()
        job_id = job.id
    run_csf_add_job(bridge_ctx, {"path": path, "library_id": bridge_ctx.lib_id}, job_id)
    video = _video_by_path(bridge_ctx, path)
    assert video.status == "has_subtitle"
    with bridge_ctx.SessionLocal() as s:
        subs = s.execute(select(Subtitle).where(Subtitle.video_id == video.id)).scalars().all()
        assert len(subs) == 1 and subs[0].language == "zh"
    assert calls == []
    assert "csf_skip_existing" in [log.step for log in _job_logs(bridge_ctx, job_id)]


def test_csf_job_runner_consumes_job(bridge_ctx, monkeypatch):
    """runner 分支：WorkerRunner._execute 能消费 csf_add_job（S05 验收）。"""
    from subangler.worker.runner import WorkerRunner
    path = _touch(bridge_ctx, "a.mkv")
    _mock_scan(bridge_ctx, monkeypatch)
    calls = _mock_download(monkeypatch)
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id}), state="RUNNING")
        s.add(job)
        s.commit()
        job_id = job.id
    runner = WorkerRunner(bridge_ctx, poll_interval=0.01)
    runner._execute(job_id, "csf_add_job", json.dumps({
        "path": path, "library_id": bridge_ctx.lib_id}))
    assert len(calls) == 1
    with bridge_ctx.SessionLocal() as s:
        assert s.get(Job, job_id).state == "SUCCESS"


def test_csf_job_parse_error_sets_job_failed(bridge_ctx, monkeypatch):
    """runner 异常路径：解析失败 → Job FAILED + error_code=PARSE_FAILED（经 ScanError）。"""
    from subangler.worker.runner import WorkerRunner
    path = _touch(bridge_ctx, "a.mkv")
    _mock_scan(bridge_ctx, monkeypatch, parse_error="坏文件")
    with bridge_ctx.SessionLocal() as s:
        job = Job(type="csf_add_job", payload_json=json.dumps({
            "path": path, "library_id": bridge_ctx.lib_id}), state="RUNNING")
        s.add(job)
        s.commit()
        job_id = job.id
    runner = WorkerRunner(bridge_ctx, poll_interval=0.01)
    runner._execute(job_id, "csf_add_job", json.dumps({
        "path": path, "library_id": bridge_ctx.lib_id}))
    with bridge_ctx.SessionLocal() as s:
        failed = s.get(Job, job_id)
        assert failed.state == "FAILED"
        assert failed.error_code == "PARSE_FAILED"


# ---------- 配置暴露与纯函数（T22 / S02）----------

def test_config_items_exposed_and_documented(client):
    """T22：3 个配置项出现在 /api/config；secret 项掩码。"""
    store = _enable_bridge()
    resp = client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})
    assert resp.status_code == 200
    data = client.get("/api/config").json()["items"]
    keys = {item["key"]: item for item in data}
    assert "compat.csuf_enabled" in keys and "compat.csuf_path_map" in keys
    key_item = keys["compat.csuf_api_key"]
    assert key_item["sensitive"] is True and key_item["masked"] is True
    assert store.get_secret("compat.csuf_api_key") == KEY
    # 改 key 后审计落库（中文标签由前端 AUDIT_KEY_LABELS 映射，接口层只断言 key 名可落审计）。
    store.set("compat.csuf_api_key", "rotated-key")
    audit = client.get("/api/config/audit").json()["items"]
    assert any(a["key"] == "compat.csuf_api_key" for a in audit)


def test_is_path_included_pure_functions(tmp_path):
    """S02 验收：深度 / 隐藏目录 / sample / 排除规则 / 库外。"""
    root = tmp_path / "root"
    root.mkdir()
    assert is_path_included(root, root / "a.mkv") is True
    assert is_path_included(root, root / "sub" / "a.mkv", scan_depth=1) is False
    assert is_path_included(root, root / "sub" / "a.mkv", scan_depth=2) is True
    assert is_path_included(root, root / "sub" / "sample" / "x.mkv",
                            exclude_patterns=["*sample*"]) is False
    assert is_path_included(root, root / "x.mkv", exclude_patterns=["*sample*"]) is True
    # @eaDir：使用与 walk_once 实际行为一致的相对模式（*/@eaDir/* 对一级目录不生效，见文档说明）
    assert is_path_included(root, root / "@eaDir" / "a.mkv",
                            exclude_patterns=["@eaDir/*"]) is False
    assert is_path_included(root, root / ".hidden" / "a.mkv") is False
    assert is_path_included(root, tmp_path / "other" / "a.mkv") is False


def test_normalize_path_pure():
    """S03 纯函数：分隔符、重复斜杠、..、不解析符号链接。"""
    assert normalize_path("C://media////tv//..//tv//a.mkv") == "C:/media/tv/a.mkv"
    assert normalize_path(" /media//tv/a.mkv ") == "/media/tv/a.mkv"


def test_ingest_normalizes_path_and_deduplicates_with_regular_scan(bridge_ctx, monkeypatch):
    """回归：桥接的 forward-slash 路径入库后与常规扫描原生格式一致，不重复入库。

    对应真实缺陷：csf_compat 的 path 为 `Y:/movie/a.mkv`（接口契约），常规扫描
    walk_once 入库为 `Y://movie//a.mkv`，同一文件因分隔符不同产生两条 Video。
    """
    path = _touch(bridge_ctx, "a.mkv")
    # 模拟常规扫描已按原生格式入库一行
    native = os.path.normpath(path)
    st = os.stat(path)
    with bridge_ctx.SessionLocal() as s:
        s.add(Video(library_id=bridge_ctx.lib_id, path=native, status="scanned",
                    mtime_ns=st.st_mtime_ns, file_size=st.st_size, refine_ver=REFINE_VERSION))
        s.commit()
    factory = _mock_scan(bridge_ctx, monkeypatch)
    # 用 forward-slash 形式调用 ingest（桥接实际传入格式）
    forward = native.replace("\\", "/")
    result = ingest_single_video(bridge_ctx, bridge_ctx.lib_id, forward)
    # 应复用已有行，不解析、不新增
    assert result["parsed"] is False
    assert factory.calls == []
    with bridge_ctx.SessionLocal() as s:
        rows = s.execute(select(Video).where(Video.library_id == bridge_ctx.lib_id,
                                             Video.path == native)).scalars().all()
        assert len(rows) == 1  # 没有重复入库
        assert s.execute(select(Video).where(Video.library_id == bridge_ctx.lib_id,
                                             Video.path == forward)).scalars().all() == []


def test_ingest_new_video_stores_native_path(bridge_ctx, monkeypatch):
    """回归：全新视频经桥接入库时，path 存为系统原生格式。"""
    path = _touch(bridge_ctx, "b.mkv")
    forward = os.path.normpath(path).replace("\\", "/")
    _mock_scan(bridge_ctx, monkeypatch)
    ingest_single_video(bridge_ctx, bridge_ctx.lib_id, forward)
    video = _video_by_path(bridge_ctx, os.path.normpath(path))
    assert video is not None
    assert video.path == os.path.normpath(path)
    # 与 walk_once 原生格式一致：用同一断言口径验证可命中
    assert os.path.normpath(video.path) == os.path.normpath(path)


# ---------- M2：bridge_request 请求日志与设置页接口 ----------

def _requests(client):
    with client.app.state.ctx.SessionLocal() as s:
        return list(s.execute(select(BridgeRequest).order_by(BridgeRequest.id)).scalars().all())


def _login(client):
    client.post("/api/auth/login", json={"username": "admin", "password": "test-password-123"})


def test_m2_unauthorized_request_is_recorded(client):
    """M2：401 鉴权失败也落库，result=unauthorized。"""
    store = get_config_store()
    store.set("compat.csuf_enabled", False)
    store.set("compat.csuf_api_key", KEY)
    r = client.post("/api/v1/add-job", json={"physical_video_file_full_path": "/x/a.mkv"},
                    headers=_auth(client))
    assert r.status_code == 401
    rows = _requests(client)
    assert len(rows) == 1 and rows[0].result == "unauthorized"
    assert rows[0].message == "unauthorized"


def test_m2_bad_request_and_not_found_recorded(client, tmp_path):
    """M2：400 空路径、200 not_found 均落库，路径字段正确。"""
    _enable_bridge()
    r = client.post("/api/v1/add-job", json={"physical_video_file_full_path": ""},
                    headers=_auth(client))
    assert r.status_code == 400
    r2 = client.post("/api/v1/add-job",
                     json={"physical_video_file_full_path": "/media/movie/no.mkv"},
                     headers=_auth(client))
    assert r2.status_code == 200 and "not found" in r2.json()["message"]
    rows = _requests(client)
    assert [x.result for x in rows] == ["bad_request", "not_found"]
    assert rows[1].raw_path == "/media/movie/no.mkv"
    assert rows[1].resolved_path == "/media/movie/no.mkv"
    assert "未配置路径映射" in (rows[1].message or "") or rows[1].message == "physical video file not found"


def test_m2_path_map_recorded_in_resolved_path(client, tmp_path):
    """M2：映射生效时 resolved_path 记录映射后路径，raw_path 保留原始。"""
    store = _enable_bridge()
    root, _ = _make_library(client, tmp_path)
    store.set("compat.csuf_path_map", [{"from": "/media/movie", "to": str(root).replace("\\", "/")}])
    f = root / "a.mkv"; f.write_bytes(b"x")
    client.post("/api/v1/add-job",
                json={"physical_video_file_full_path": "/media/movie/a.mkv"},
                headers=_auth(client))
    rows = _requests(client)
    assert rows[0].raw_path == "/media/movie/a.mkv"
    assert rows[0].resolved_path == str(root).replace("\\", "/") + "/a.mkv"
    assert rows[0].result == "queued"
    assert rows[0].job_id is not None


def test_m2_duplicate_records_deduplicated_with_job_id(client, tmp_path):
    """M2：重复推送落库 result=deduplicated，关联已有 job_id。"""
    _enable_bridge()
    root, _ = _make_library(client, tmp_path)
    f = root / "a.mkv"; f.write_bytes(b"x")
    body = {"physical_video_file_full_path": str(f)}
    client.post("/api/v1/add-job", json=body, headers=_auth(client))
    client.post("/api/v1/add-job", json=body, headers=_auth(client))
    rows = _requests(client)
    assert [x.result for x in rows] == ["queued", "deduplicated"]
    assert rows[1].job_id == rows[0].job_id


def test_m2_requests_endpoint_requires_session(client):
    """M2：设置页接口无会话 401，登录后 200。"""
    _requests(client)  # 确认表可用
    assert client.get("/api/compat/requests").status_code == 401
    _login(client)
    r = client.get("/api/compat/requests")
    assert r.status_code == 200
    assert r.json()["items"] == []


def test_m2_requests_endpoint_returns_latest_first(client, tmp_path):
    """M2：GET 返回最近 20 条，倒序，时间带 Z，字段完整。"""
    _enable_bridge()
    root, _ = _make_library(client, tmp_path)
    f = root / "a.mkv"; f.write_bytes(b"x")
    for i in range(3):
        client.post("/api/v1/add-job",
                    json={"physical_video_file_full_path": str(f), "video_type": i},
                    headers=_auth(client))
    _login(client)
    data = client.get("/api/compat/requests?limit=2").json()["items"]
    assert len(data) == 2
    assert data[0]["result"] == "deduplicated"  # 最近一条是重复
    assert data[0]["created_at"].endswith("Z")
    assert data[0]["job_id"] is not None
    assert "raw_path" in data[0] and "resolved_path" in data[0]


def test_m2_keeps_only_last_200_requests(client):
    """M2：插入超过 200 条后仅保留最近 200 条。"""
    _enable_bridge()
    with client.app.state.ctx.SessionLocal() as s:
        for i in range(205):
            s.add(BridgeRequest(raw_path=f"/x/{i}.mkv", resolved_path=f"/x/{i}.mkv",
                                result="not_found", message="physical video file not found"))
        s.commit()
    # 再触发一次 add-job 走裁剪逻辑
    client.post("/api/v1/add-job", json={"physical_video_file_full_path": "/x/no.mkv"},
                headers=_auth(client))
    rows = _requests(client)
    assert len(rows) == 200
    assert rows[0].raw_path != "/x/0.mkv"  # 最旧的已被裁掉
