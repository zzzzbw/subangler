"""任务处理：scan_library 与 download_batch。

任务状态机 PENDING -> RUNNING -> SUCCESS/PARTIAL/FAILED。
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select, update
from sqlalchemy.orm import sessionmaker

from ..config import ConfigStore
from ..core.db import make_engine, utcnow_naive
from ..core.models import Base, CandidateRow, DecisionLog, Job, MediaLibrary, Subtitle, Video, ensure_schema
from ..core.orchestrator import DownloadOutcome, DownloadOrchestrator, OrchestratorConfig
from ..core.quota import QuotaManager
from ..core.subliminal_adapter import (
    REFINE_VERSION,
    SubliminalKernel,
    is_same_base_language,
    match_sibling_subtitles,
    walk_once,
)

# 系统固定单中文：外挂字幕对账与状态推导的目标语言。
TARGET_LANGUAGES = ("zh",)


def _is_target_language(code: str) -> bool:
    return is_same_base_language(code, TARGET_LANGUAGES)


def _derive_status(session, video_id: int, has_embedded: bool, skip_existing: bool) -> str:
    """按方案 §5.1 推导重置后的状态：外挂字幕 > 内嵌轨 > 缺字幕。"""
    has_external = bool(session.execute(
        select(Subtitle.id).where(Subtitle.video_id == video_id).limit(1)
    ).scalar_one_or_none())
    if has_external:
        return "has_subtitle"
    if has_embedded and skip_existing:
        return "embedded_subtitle"
    return "scanned"
from ..providers.custom.factory import build_custom_providers

logger = logging.getLogger(__name__)

ProgressCB = Callable[[int, str], None]

# 配额等待相关 step 的附加字段：落库到 candidate_json，供任务页决策日志展示。
_EXTRA_FIELDS: dict[str, tuple[str, ...]] = {
    "quota_wait": ("trigger", "wait_seconds"),
    "provider_waiting": ("wait_seconds",),
    "quota_resumed": ("waited_seconds",),
    "quota_fallback": ("from_provider", "to_provider"),
    "quota_unprocessed": ("trigger", "wait_seconds"),
}


@dataclass
class TaskContext:
    db_path: str
    config_store: ConfigStore

    def __post_init__(self) -> None:
        self.engine = make_engine(self.db_path)
        Base.metadata.create_all(self.engine)
        ensure_schema(self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.quota = QuotaManager(self.db_path)

    def close(self) -> None:
        """释放进程级上下文持有的数据库连接池。"""
        self.engine.dispose()
        self.quota.engine.dispose()

    def orchestrator(self, progress: ProgressCB | None = None, job_id: int | None = None,
                     wait_fn: Callable[[dict[str, float]], bool] | None = None) -> DownloadOrchestrator:
        store = self.config_store
        enabled = list(store.get("providers.enabled") or [])

        def _int_cfg(key: str, default: int) -> int:
            raw = store.get(key)
            return default if raw in (None, "") else int(raw)

        # 系统固定为单中文：只跑中文轮，不请求英文、不产生英文字幕与英文日志。
        # 历史英文字幕文件保留不动，状态仍按"有字幕"处理。
        cfg = OrchestratorConfig(
            languages=["zh"],
            min_score=_int_cfg("providers.min_score", 60),
            providers=enabled,
            selection_mode=str(store.get("providers.selection_mode") or "score"),
            provider_order=list(store.get("providers.priority") or []),
            skip_existing=bool(store.get("output.skip_existing")),
            single_file=False,
            rate_limits=dict(store.get("providers.rate_limit") or {}),
            quota_wait_enabled=bool(store.get("providers.quota_wait_enabled")),
            quota_wait_max_seconds=_int_cfg("providers.quota_wait_max_seconds", 600),
            quota_wait_max_retries=_int_cfg("providers.quota_wait_max_retries", 2),
        )
        configs: dict[str, Any] = {}
        api_key = store.get_secret("credentials.opensubtitles_api_key")
        username = store.get_secret("credentials.opensubtitles_username")
        password = store.get_secret("credentials.opensubtitles_password")
        if api_key:
            configs["opensubtitlescom"] = {"api_key": api_key, "username": username, "password": password}

        kernel = SubliminalKernel(provider_names=cfg.providers, provider_configs=configs)
        # 自建 Provider（按配置构建，凭证缺失自动跳过）
        custom = build_custom_providers(enabled, store, self.quota)

        def on_decision(record: dict[str, Any]) -> None:
            with self.SessionLocal() as session:
                # provider_searched / scan 等步骤带 found 计数，一并落库供前端展示"找到 N 个候选"。
                candidates = record.get("candidates")
                if candidates is None and record.get("found") is not None:
                    candidates = {"found": record["found"]}
                if candidates is None and record.get("mode") is not None:
                    candidates = {"mode": record["mode"]}
                if candidates is None and record.get("step") in _EXTRA_FIELDS:
                    candidates = {k: record[k] for k in _EXTRA_FIELDS[record["step"]] if k in record}
                session.add(DecisionLog(
                    job_id=record.get("job_id"),
                    video_id=record.get("video_id"),
                    step=str(record.get("step", "")),
                    provider=record.get("provider"),
                    language=record.get("lang"),
                    candidate_json=json.dumps(candidates, ensure_ascii=False) if candidates else None,
                    score=record.get("score") or record.get("best"),
                    reason=record.get("reason") or record.get("error"),
                    latency_ms=record.get("latency_ms"),
                ))
                session.commit()

        return DownloadOrchestrator(
            config=cfg,
            kernel=kernel,
            quota=self.quota,
            cache_path=str(Path(self.db_path).parent / "search_cache.dbm"),
            on_decision=on_decision,
            custom_providers=custom,
            on_progress=progress,
            job_id=job_id,
            wait_fn=wait_fn,
        )


def set_job_state(ctx: TaskContext, job_id: int, state: str, progress: int | None = None,
                  error_code: str | None = None, error_message: str | None = None) -> None:
    with ctx.SessionLocal() as session:
        job = session.get(Job, job_id)
        if not job:
            return
        job.state = state
        if state in {"SUCCESS", "PARTIAL", "FAILED"}:
            job.finished_at = utcnow_naive()
        elif state in {"PENDING", "RUNNING"}:
            job.finished_at = None
        if progress is not None:
            job.progress = progress
        if error_code:
            job.error_code = error_code
        if error_message:
            job.error_message = error_message[:2000]
        session.commit()


def enqueue_scan(session, library_id: int, mode: str = "incremental") -> tuple[Job, bool]:
    """扫描任务入队：同一库已有 PENDING/RUNNING 的扫描则复用，不重复建任务。

    去重不区分 mode：两个扫描任务会互相覆盖状态。调用方可从 payload 读出
    existing_mode，在显式要求全量却被去重时提示用户。
    """
    pending = session.execute(
        select(Job).where(
            Job.type == "scan_library",
            Job.state.in_(("PENDING", "RUNNING")),
        ).order_by(Job.id)
    ).scalars().all()
    for job in pending:
        try:
            payload = json.loads(job.payload_json or "{}")
        except (ValueError, TypeError):
            continue
        if payload.get("library_id") == library_id:
            return job, False
    job = Job(
        type="scan_library",
        payload_json=json.dumps({"library_id": library_id, "mode": mode}, ensure_ascii=False),
        state="PENDING",
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job, True


def _job_log(ctx: TaskContext, job_id: int | None, step: str, reason: str,
             candidates: dict[str, Any] | None = None) -> None:
    """写一条任务级决策日志，供任务详情展示。"""
    if job_id is None:
        return
    with ctx.SessionLocal() as session:
        session.add(DecisionLog(
            job_id=job_id, step=step, reason=reason,
            candidate_json=json.dumps(candidates, ensure_ascii=False) if candidates is not None else None,
        ))
        session.commit()


def _outcome_reason(outcome: DownloadOutcome) -> str:
    """把下载结果转成人类可读文案，避免把统计值塞进错误提示。"""
    if outcome.status == "downloaded":
        text = f"已保存字幕：{outcome.subtitle_path or '—'}"
        extras = []
        if outcome.provider:
            extras.append(outcome.provider)
        if outcome.score is not None:
            extras.append(f"{outcome.score} 分")
        return f"{text}（{'，'.join(extras)}）" if extras else text
    if outcome.status == "skipped_existing":
        return "已有对应语言字幕，按设置跳过"
    if outcome.status == "no_candidate":
        return "所有字幕源均未找到候选"
    if outcome.status == "below_threshold":
        return f"最高分 {outcome.score or 0} 低于阈值，未自动采用"
    if outcome.status == "throttled":
        return f"字幕源限流或熔断，已跳过：{outcome.reason}" if outcome.reason else "字幕源限流或熔断，已跳过"
    if outcome.status == "quota_pending":
        base = "配额等待超出上限，本轮未处理（视频仍为缺字幕，可稍后重新下载）"
        return f"{base}：{outcome.reason}" if outcome.reason else base
    if outcome.status == "failed":
        return f"下载失败：{outcome.reason}" if outcome.reason else "下载失败"
    return outcome.reason or outcome.status


class ScanError(ValueError):
    """护栏未通过：任务 FAILED，错误码落到 Job.error_code。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.error_code = code


def _last_successful_scan_time(ctx: TaskContext, library_id: int) -> datetime | None:
    """该库最近一次成功扫描的时间（naive UTC）；无记录时回退到库内最大更新时间。"""
    with ctx.SessionLocal() as session:
        jobs = session.execute(
            select(Job).where(Job.type == "scan_library", Job.state == "SUCCESS")
            .order_by(Job.finished_at.desc()).limit(50)
        ).scalars().all()
        for job in jobs:
            try:
                payload = json.loads(job.payload_json or "{}")
            except (ValueError, TypeError):
                continue
            if payload.get("library_id") == library_id:
                return job.finished_at or job.created_at
        max_updated = session.execute(
            select(Video.updated_at).where(Video.library_id == library_id)
            .order_by(Video.updated_at.desc()).limit(1)
        ).scalar_one_or_none()
        return max_updated


def _scan_log(session, job_id: int | None, step: str, reason: str,
              candidates: dict[str, Any] | None = None) -> None:
    """在调用方的事务里写日志：不新开 session、不 commit（避免抢写锁）。"""
    if job_id is None:
        return
    session.add(DecisionLog(
        job_id=job_id, step=step, reason=reason,
        candidate_json=json.dumps(candidates, ensure_ascii=False) if candidates is not None else None,
    ))


def run_scan_library(ctx: TaskContext, library_id: int, job_id: int | None = None,
                     progress: ProgressCB | None = None, *, mode: str = "incremental") -> dict[str, Any]:
    """增量/全量扫描媒体库：一次遍历 + 指纹比对 + 单写事务。

    顺序：短事务读快照 → 唯一一次遍历 → 护栏 → 分类 → 解析 → 解析后复查 →
    单写事务（upsert / S05 失联与移动 / S06 对账与状态 / S13 自动下载） → commit → 写任务状态。
    """
    started = time.monotonic()
    if mode not in {"incremental", "full"}:
        raise ValueError(f"不支持的扫描模式: {mode}")

    # 事务 1：读库配置与库内快照，立即关闭。
    with ctx.SessionLocal() as session:
        lib = session.get(MediaLibrary, library_id)
        if not lib:
            raise ValueError(f"媒体库不存在: {library_id}")
        root = lib.root_path
        scan_depth = lib.scan_depth
        try:
            exclude_patterns = json.loads(lib.exclude_patterns or "[]")
            if not isinstance(exclude_patterns, list):
                exclude_patterns = []
        except (ValueError, TypeError):
            exclude_patterns = []
        first_scan = lib.last_scan_json is None
        rows = {
            v.path: (v.id, v.mtime_ns, v.file_size, v.refine_ver, v.status, v.title, v.updated_at)
            for v in session.execute(select(Video).where(Video.library_id == library_id)).scalars()
        }

    listing = walk_once(root, scan_depth=scan_depth, exclude_patterns=exclude_patterns)

    # 护栏：空库优先于读错；历史 missing 行不参与分子分母。
    non_missing = {p: info for p, info in rows.items() if info[4] != "missing"}
    not_seen = set(non_missing) - set(listing.videos)
    not_seen -= set(listing.stat_errors)
    not_seen = {p for p in not_seen if not os.path.exists(p)}
    if mode == "incremental":
        if non_missing and not listing.videos:
            raise ScanError("LIBRARY_EMPTY", "未发现任何视频，存储可能未就绪，本轮未更新")
        if non_missing:
            limit = max(5, int(0.3 * len(non_missing)))
            if len(not_seen) >= limit:
                pct = round(len(not_seen) * 100 / len(non_missing))
                raise ScanError("STORAGE_NOT_READY",
                                f"本轮有 {len(not_seen)} 个视频（{pct}%）未出现，疑似存储未就绪，"
                                "本轮未更新。如确认文件已移走，请执行全量扫描")

    # 分类：reused / backfill / to_refine。
    last_ok = _last_successful_scan_time(ctx, library_id)
    reused = 0
    backfill_paths: set[str] = set()
    to_refine: list[str] = []
    for path, (mtime_ns, size) in listing.videos.items():
        row = rows.get(path)
        fingerprint = None
        if row:
            _, db_mtime, db_size, db_ver, *_ = row
            fingerprint = (db_mtime, db_size, db_ver)
        if mode == "incremental" and fingerprint == (mtime_ns, size, REFINE_VERSION):
            reused += 1
        elif (mode == "incremental" and first_scan and row and row[1] is None
              and last_ok is not None
              and datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=timezone.utc).replace(tzinfo=None) <= last_ok):
            backfill_paths.add(path)
            reused += 1
        else:
            to_refine.append(path)

    orch = ctx.orchestrator(progress, job_id=job_id)
    infos = orch.scan_videos(root, to_refine)

    # 全部解析完后统一复查（判断正在写入）：指纹不一致计 skipped_unstable，
    # os.stat 失败（文件被移走）计 failed，两者都不入库。
    current: dict[str, tuple[int, int]] = {}
    skipped_unstable: list[str] = []
    parse_failed: list[str] = []
    usable: list[dict[str, Any]] = []
    for info in infos:
        path = info["path"]
        if info.get("parse_error") or not info.get("duration"):
            parse_failed.append(path)
            continue
        try:
            st = os.stat(path)
        except OSError:
            parse_failed.append(path)
            continue
        now_fp = (st.st_mtime_ns, st.st_size)
        if now_fp != listing.videos.get(path):
            skipped_unstable.append(path)
            continue
        current[path] = now_fp
        usable.append(info)

    # 事务 2：所有写入用同一个 session，最后 commit 一次。
    added_paths: set[str] = set()
    changed_paths: set[str] = set()
    reparsed = 0
    failed = len(parse_failed)
    moved = 0
    missing = 0
    subtitles_found = 0
    subtitles_removed = 0
    skip_existing = bool(ctx.config_store.get("output.skip_existing"))
    with ctx.SessionLocal() as session:
        for path in backfill_paths:
            row = rows.get(path)
            if not row:
                continue
            video = session.get(Video, row[0])
            if video:
                video.mtime_ns, video.file_size, video.refine_ver = listing.videos[path] + (REFINE_VERSION,)

        # 为每个待新增路径准备入库字段；顺带保存解析出的 hash，供移动识别使用。
        new_video_vals: dict[str, dict[str, Any]] = {}
        for info in usable:
            path = info["path"]
            if path in rows:
                continue
            mtime_ns, size = current[path]
            video_hash = (info.get("hashes") or {}).get("opensubtitles")
            new_video_vals[path] = {
                "title": info.get("title"), "year": info.get("year"),
                "season": info.get("season"), "episode": info.get("episode"),
                "video_hash": video_hash,
                "fps": str(info.get("frame_rate") or "") or None,
                "embedded_langs": ",".join(info.get("subtitle_languages") or []) or None,
                "mtime_ns": mtime_ns, "file_size": size, "refine_ver": REFINE_VERSION,
            }

        # 移动识别：新增路径与 not_seen 的旧行 size + hash 相同 → 更新旧行路径，不当新增。
        moved_from: dict[str, str] = {}
        for new_path, vals in new_video_vals.items():
            new_hash = vals.get("video_hash")
            if not new_hash:
                continue
            for old_path in list(not_seen):
                old_row = rows.get(old_path)
                if not old_row:
                    continue
                old = session.get(Video, old_row[0])
                if old is None or old.file_size != vals["file_size"] or old.video_hash != new_hash:
                    continue
                for key in ("path", "title", "year", "season", "episode", "video_hash", "fps",
                            "embedded_langs", "mtime_ns", "file_size", "refine_ver"):
                    setattr(old, key, vals[key] if key != "path" else new_path)
                _scan_log(session, job_id, "scan_moved", f"视频移动：{old_path} → {new_path}",
                          {"video": new_path, "from": old_path, "to": new_path})
                moved += 1
                moved_from[new_path] = old_path
                not_seen.discard(old_path)
                break

        # upsert 元数据与指纹（status 在对账后统一按规则处理）。
        reset_paths: set[str] = set()
        for info in usable:
            path = info["path"]
            row = rows.get(path)
            mtime_ns, size = current[path]
            if row:
                video = session.get(Video, row[0])
                for key, value in {
                    "title": info.get("title"), "year": info.get("year"),
                    "season": info.get("season"), "episode": info.get("episode"),
                    "video_hash": (info.get("hashes") or {}).get("opensubtitles"),
                    "fps": str(info.get("frame_rate") or "") or None,
                    "embedded_langs": ",".join(info.get("subtitle_languages") or []) or None,
                    "mtime_ns": mtime_ns, "file_size": size, "refine_ver": REFINE_VERSION,
                }.items():
                    setattr(video, key, value)
                db_mtime, db_size, db_ver = row[1], row[2], row[3]
                if mode == "full":
                    reparsed += 1
                elif db_mtime is None or db_size is None or db_ver is None:
                    changed_paths.add(path)
                elif (db_mtime, db_size) != (mtime_ns, size):
                    changed_paths.add(path)
                else:
                    reparsed += 1
            elif path not in moved_from:
                vals = new_video_vals[path]
                session.add(Video(library_id=library_id, path=path, status="scanned", **vals))
                if mode == "incremental":
                    added_paths.add(path)
                else:
                    reparsed += 1
            reset_paths.add(path)

        # 失联：目录读错时本轮不标；只改 status，不删行、不动字幕/候选/日志。
        if not listing.errors:
            for old_path in not_seen:
                row = rows.get(old_path)
                if row:
                    video = session.get(Video, row[0])
                    if video:
                        video.status = "missing"
                        missing += 1

        # 外挂字幕对账（先于状态处理）：只处理本轮出现的视频（含移动过的）。
        present_videos: dict[str, Video] = {}
        for path in listing.videos:
            row = rows.get(path)
            if path in moved_from:
                # 移动过的新路径取旧行对象
                old = session.get(Video, rows[moved_from[path]][0]) if moved_from[path] in rows else None
                if old:
                    present_videos[path] = old
            elif row:
                present_videos[path] = session.get(Video, row[0])
            elif path in new_video_vals:
                present_videos[path] = session.execute(
                    select(Video).where(Video.library_id == library_id, Video.path == path)
                ).scalar_one_or_none()

        present_files = {
            os.path.normcase(os.path.normpath(os.path.join(d, n)))
            for d, names in listing.files.items() for n in names
        }
        subtitle_changed: set[str] = set()
        # R2 移除：字幕记录文件已不在清单里 → 删除记录。
        for path, video in present_videos.items():
            if video is None:
                continue
            for sub in list(session.execute(select(Subtitle).where(Subtitle.video_id == video.id)).scalars()):
                if os.path.normcase(os.path.normpath(sub.path)) not in present_files:
                    session.delete(sub)
                    subtitles_removed += 1
                    subtitle_changed.add(path)
                    _scan_log(session, job_id, "scan_subtitle_removed", f"移除外挂字幕记录：{sub.path}",
                              {"video": path, "path": sub.path})
        # R1 发现：无目标语言记录的视频，找同目录外挂字幕，取第一个登记。
        for path, video in present_videos.items():
            if video is None:
                continue
            subs = session.execute(select(Subtitle).where(Subtitle.video_id == video.id)).scalars().all()
            if any(_is_target_language(sub.language) for sub in subs):
                continue
            directory = os.path.dirname(path)
            matches = match_sibling_subtitles(path, listing.files.get(directory, set()), TARGET_LANGUAGES)
            if matches:
                lang, filename = matches[0]
                sub_path = os.path.join(directory, filename)
                session.add(Subtitle(video_id=video.id, language="zh", path=sub_path,
                                     provider=None, hash=None, score=None, is_manual=True))
                subtitles_found += 1
                subtitle_changed.add(path)
                _scan_log(session, job_id, "scan_subtitle_found", f"发现外挂字幕：{sub_path}",
                          {"video": path, "path": sub_path, "language": lang})

        # 状态处理（方案 §5.1）：文件被重新解析才重置；文件未变时只处理两种例外。
        for path, video in present_videos.items():
            if video is None:
                continue
            row = rows.get(path) or (rows.get(moved_from[path]) if path in moved_from else None)
            old_status = row[4] if row else None
            if path in reset_paths:
                # 本轮重新解析（新增 / 变更 / 全量 / 移动）→ 重置状态
                has_embedded = bool(video.embedded_langs)
                video.status = _derive_status(session, video.id, has_embedded, skip_existing)
            elif old_status == "missing":
                # 文件未变但脱离失联 → 推导
                has_embedded = bool(video.embedded_langs)
                video.status = _derive_status(session, video.id, has_embedded, skip_existing)
            elif path in subtitle_changed:
                # 文件未变但字幕记录变化 → 按现实修正
                has_embedded = bool(video.embedded_langs)
                video.status = _derive_status(session, video.id, has_embedded, skip_existing)
            # 其他情况：不写 status，保留 needs_attention

        # 自动下载候选：本轮新增/变更且最终为 scanned（全量模式为空）。
        # 失联移回、字幕记录变化、补指纹、版本重解析都不在 added/changed 里，自然排除。
        auto_ids: list[int] = []
        if mode == "incremental":
            for path in sorted(added_paths | changed_paths):
                video = present_videos.get(path)
                if video is not None and video.status == "scanned":
                    auto_ids.append(video.id)

        auto_download_job_id: int | None = None
        if (auto_ids and job_id is not None
                and bool(ctx.config_store.get("library.auto_download_after_scan"))):
            idem = f"scan-auto-download:{job_id}"
            exists = session.execute(
                select(Job.id).where(Job.idempotency_key == idem)
            ).scalar_one_or_none()
            if exists is None:
                auto_job = Job(
                    type="download_batch",
                    payload_json=json.dumps({
                        "video_ids": auto_ids,
                        "languages": ["zh"],
                        "source_job_id": job_id,
                    }, ensure_ascii=False),
                    state="PENDING",
                    idempotency_key=idem,
                )
                session.add(auto_job)
                session.flush()  # 只拿 id，不 commit——整轮扫描写入同一事务
                auto_download_job_id = auto_job.id

        summary = {
            "mode": mode,
            "duration_s": round(time.monotonic() - started, 2),
            "added": len(added_paths),
            "changed": len(changed_paths),
            "reparsed": reparsed,
            "reused": reused,
            "failed": failed,
            "skipped_unstable": len(skipped_unstable),
            "missing": missing,
            "moved": moved,
            "subtitles_found": subtitles_found,
            "subtitles_removed": subtitles_removed,
            "unreadable_dirs": listing.errors,
            "auto_download_job_id": auto_download_job_id,
        }
        auto_note = f"，已创建下载任务 #{auto_download_job_id}" if auto_download_job_id else ""
        # 目录读错时本轮不标失联，必须在任务详情里说清楚，否则用户只看到「失联 0」。
        unreadable_note = (f"，{len(listing.errors)} 个目录读取失败（本轮未标记失联）"
                           if listing.errors else "")
        _scan_log(session, job_id, "scan_summary",
                  f"{'增量' if mode == 'incremental' else '全量'}扫描完成：耗时 {summary['duration_s']} 秒，"
                  f"新增 {summary['added']}，变更 {summary['changed']}，复用 {summary['reused']}，"
                  f"失败 {summary['failed']}，失联 {summary['missing']}，跳过 {summary['skipped_unstable']}"
                  f"{unreadable_note}{auto_note}",
                  summary)
        lib2 = session.get(MediaLibrary, library_id)
        lib2.last_scan_at = utcnow_naive()
        lib2.last_scan_json = json.dumps(summary, ensure_ascii=False)
        session.commit()

    if job_id is not None:
        set_job_state(ctx, job_id, "SUCCESS", 100)
    logger.info("scan library %s done: %s", library_id, summary)
    return summary


def _active_download_contains(ctx: TaskContext, video_id: int) -> bool:
    """是否存在 PENDING/RUNNING 的 download_batch 任务，其 video_ids 含该视频。"""
    with ctx.SessionLocal() as session:
        jobs = session.execute(
            select(Job).where(Job.type == "download_batch",
                              Job.state.in_(("PENDING", "RUNNING")))
        ).scalars().all()
    for job in jobs:
        try:
            payload = json.loads(job.payload_json or "{}")
        except (ValueError, TypeError):
            continue
        ids = (payload.get("video_ids") or []) if isinstance(payload, dict) else []
        if any(str(x) == str(video_id) for x in ids):
            return True
    return False


def run_csf_add_job(ctx: TaskContext, payload: dict[str, Any], job_id: int | None = None,
                    progress: ProgressCB | None = None) -> dict[str, Any]:
    """NAS-TOOLS 推送的单视频任务：查库 → 缺则单文件扫描新增 → 已有字幕/已在队列则跳过 → 下载。"""
    path = str(payload.get("path") or "")
    library_id = int(payload.get("library_id") or 0)
    _job_log(ctx, job_id, "csf_lookup", f"查库并处理推送：{path}",
             {"path": path, "library_id": library_id, "source": payload.get("source")})
    result = ingest_single_video(ctx, library_id, path, job_id=job_id, progress=progress)
    video_id, status = result["video_id"], result["status"]
    if status in ("has_subtitle", "embedded_subtitle"):
        _job_log(ctx, job_id, "csf_skip_existing",
                 f"已有中文字幕（{status}），跳过下载", {"video_id": video_id, "status": status})
        set_job_state(ctx, job_id, "SUCCESS", 100)
        return {"skipped": "existing", "video_id": video_id}
    if _active_download_contains(ctx, video_id):
        _job_log(ctx, job_id, "csf_skip_queued",
                 "已有下载任务在排队或执行，跳过下载", {"video_id": video_id})
        set_job_state(ctx, job_id, "SUCCESS", 100)
        return {"skipped": "queued", "video_id": video_id}
    return run_download_batch(ctx, [video_id], ["zh"], job_id=job_id, progress=progress)


def ingest_single_video(ctx: TaskContext, library_id: int, path: str,
                        job_id: int | None = None,
                        progress: ProgressCB | None = None) -> dict[str, Any]:
    """单文件按需入库（设计 §5.5）：先查库，指纹一致则复用；否则只解析这一个文件。

    返回 {"video_id": int, "status": str, "parsed": bool}。
    不写 media_library.last_scan_*、不建自动下载任务。
    """
    # 桥接入口传来的路径是 forward-slash 规范形式（接口契约），而常规扫描
    # walk_once 用系统原生分隔符入库（Windows 为反斜杠）。入库前统一为原生
    # 格式，否则同一文件会因分隔符不同被当成两条记录重复入库。
    path = os.path.normpath(path)

    # 事务 1：短事务读库配置与库内快照，立即关闭。
    with ctx.SessionLocal() as session:
        lib = session.get(MediaLibrary, library_id)
        if not lib:
            raise ScanError("PATH_NOT_IN_LIBRARY", f"媒体库不存在: {library_id}")
        root = lib.root_path
        row = session.execute(
            select(Video.id, Video.mtime_ns, Video.file_size, Video.refine_ver, Video.status)
            .where(Video.library_id == library_id, Video.path == path)
        ).first()
        snap = tuple(row) if row else None
        skip_existing = bool(ctx.config_store.get("output.skip_existing"))

    # 当前指纹。
    try:
        st = os.stat(path)
    except OSError as exc:
        raise ScanError("FILE_NOT_FOUND", f"文件不存在或无法读取: {path}") from exc
    fp = (st.st_mtime_ns, st.st_size)

    # 指纹判定：三项全等才复用（无行 / 任一不等 / 任一为 None → 解析）。
    need_parse = True
    if snap is not None:
        db_mtime, db_size, db_ver = snap[1], snap[2], snap[3]
        if (db_mtime is not None and db_size is not None and db_ver is not None
                and (db_mtime, db_size, db_ver) == (fp[0], fp[1], REFINE_VERSION)):
            need_parse = False

    parsed_info: dict[str, Any] | None = None
    if need_parse:
        orch = ctx.orchestrator(progress, job_id=job_id)
        for attempt in range(2):
            before = fp
            infos = orch.scan_videos(root, [path])
            info = next((i for i in infos if i.get("path") == path), None)
            if info is None or info.get("parse_error") or not info.get("duration"):
                reason = info.get("parse_error") if info else "无返回"
                raise ScanError("PARSE_FAILED", f"解析失败: {reason}")
            try:
                st2 = os.stat(path)
            except OSError as exc:
                raise ScanError("FILE_NOT_FOUND", f"解析后文件不可读: {path}") from exc
            if (st2.st_mtime_ns, st2.st_size) == before:
                parsed_info = info
                fp = before
                break
            if attempt == 0:
                logger.info("csf ingest: 文件解析期间仍在变化，重试一次: %s", path)
                fp = (st2.st_mtime_ns, st2.st_size)
                continue
            raise ScanError("FILE_UNSTABLE", f"文件在解析期间持续变化: {path}")

    # 事务 2：唯一一个写事务（Video / Subtitle / DecisionLog / 状态推导）。
    subtitle_changed = False
    with ctx.SessionLocal() as session:
        video = session.get(Video, snap[0]) if snap else None
        if parsed_info is not None:
            vals = {
                "title": parsed_info.get("title"), "year": parsed_info.get("year"),
                "season": parsed_info.get("season"), "episode": parsed_info.get("episode"),
                "video_hash": (parsed_info.get("hashes") or {}).get("opensubtitles"),
                "fps": str(parsed_info.get("frame_rate") or "") or None,
                "embedded_langs": ",".join(parsed_info.get("subtitle_languages") or []) or None,
                "mtime_ns": fp[0], "file_size": fp[1], "refine_ver": REFINE_VERSION,
            }
            if video is None:
                video = Video(library_id=library_id, path=path, status="scanned", **vals)
                session.add(video)
                session.flush()  # 拿 id 供 Subtitle 与 _derive_status 使用
            else:
                for key, value in vals.items():
                    setattr(video, key, value)
            _scan_log(session, job_id, "bridge_ingest", f"单文件扫描新增：{path}",
                      {"video": path, "video_id": video.id, "parsed": True,
                       "status_before": snap[4] if snap else None})
        else:
            # need_parse=False 只在有行时成立。
            _scan_log(session, job_id, "bridge_ingest", f"复用库内元数据（指纹一致）：{path}",
                      {"video": path, "video_id": video.id, "parsed": False, "status": video.status})

        # 外挂字幕对账（R2 移除 → R1 发现），只针对本视频所在目录。
        directory = os.path.dirname(path)
        try:
            names = set(os.listdir(directory))
        except OSError:
            names = None  # 目录读不到：跳过对账，绝不因读错删记录
        if names is not None:
            present_files = {
                os.path.normcase(os.path.normpath(os.path.join(directory, n))) for n in names
            }
            for sub in list(session.execute(select(Subtitle).where(Subtitle.video_id == video.id)).scalars()):
                if os.path.normcase(os.path.normpath(sub.path)) not in present_files:
                    session.delete(sub)
                    subtitle_changed = True
                    _scan_log(session, job_id, "scan_subtitle_removed", f"移除外挂字幕记录：{sub.path}",
                              {"video": path, "path": sub.path})
            subs = session.execute(select(Subtitle).where(Subtitle.video_id == video.id)).scalars().all()
            if not any(_is_target_language(s.language) for s in subs):
                matches = match_sibling_subtitles(path, names, TARGET_LANGUAGES)
                if matches:
                    lang, filename = matches[0]
                    sub_path = os.path.join(directory, filename)
                    session.add(Subtitle(video_id=video.id, language="zh", path=sub_path,
                                         provider=None, hash=None, score=None, is_manual=True))
                    subtitle_changed = True
                    _scan_log(session, job_id, "scan_subtitle_found", f"发现外挂字幕：{sub_path}",
                              {"video": path, "path": sub_path, "language": lang})

        # 状态推导：重新解析 / 从 missing 恢复 / 字幕变化时才推导。
        if parsed_info is not None or (snap and snap[4] == "missing") or subtitle_changed:
            video.status = _derive_status(session, video.id, bool(video.embedded_langs), skip_existing)
        session.commit()
        result = {"video_id": video.id, "status": video.status, "parsed": parsed_info is not None}
    return result


def run_download_batch(ctx: TaskContext, video_ids: list[int], languages: list[str] | None = None,
                       job_id: int | None = None, progress: ProgressCB | None = None) -> dict[str, Any]:
    with ctx.SessionLocal() as session:
        videos = [session.get(Video, vid) for vid in video_ids]
        # 任务层兜底：队列里的旧任务可能含失联视频，跳过以免把 missing 覆盖成 needs_attention。
        videos = [v for v in videos if v and v.status != "missing"]
        # 指纹完整且解析版本一致时复用库内元数据，下载阶段不再 refine。
        cached_by_id: dict[int, dict[str, Any] | None] = {}
        for v in videos:
            if (v.mtime_ns is not None and v.file_size is not None
                    and v.refine_ver is not None and v.refine_ver == REFINE_VERSION):
                cached_by_id[v.id] = {
                    "mtime_ns": v.mtime_ns, "file_size": v.file_size, "refine_ver": v.refine_ver,
                    "title": v.title, "year": v.year, "season": v.season,
                    "episode": v.episode, "video_hash": v.video_hash,
                    "embedded_langs": v.embedded_langs,
                }
            else:
                cached_by_id[v.id] = None
    total = len(videos)
    current_pct = [0]

    def wait_fn(soonest: dict[str, float]) -> bool:
        """原地分片等待自建源配额恢复；每片 <= 5 秒，醒来判定 is_available。"""
        if not soonest:
            return False
        deadline = time.monotonic() + max(soonest.values())
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True  # 到点交给编排层重新判定
            slice_sec = min(5.0, remaining)
            source = min(soonest, key=lambda n: soonest[n])
            if progress:
                progress(current_pct[0], f"等待 {source} 配额恢复，约 {math.ceil(remaining)} 秒")
            time.sleep(slice_sec)
            if any(ctx.quota.is_available(n)[0] for n in soonest):
                return True

    orch = ctx.orchestrator(progress, job_id=job_id, wait_fn=wait_fn)
    # 系统固定为单中文：忽略调用方传入的语言列表，始终只下载中文。
    orch.config.languages = ["zh"]

    outcomes: list[DownloadOutcome] = []

    for idx, video in enumerate(videos):
        current_pct[0] = int(idx / max(total, 1) * 100)
        if progress:
            progress(current_pct[0], f" downloading {video.path}")
        # "已有外挂字幕"以数据库 Subtitle 表为准：下载阶段 Subliminal 单视频扫描
        # 不会把同名字幕文件关联到 Video，video.subtitle_languages 通常为空。
        with ctx.SessionLocal() as session:
            existing_langs = {
                str(row[0]) for row in session.execute(
                    select(Subtitle.language).where(Subtitle.video_id == video.id)
                ).all()
            }
        batch = orch.download_video(video.path, existing_languages=existing_langs,
                                    cached=cached_by_id.get(video.id))
        # 按视频聚合本次下载结果，决定最终视频状态：
        # 任一语言成功 → has_subtitle；全部语言失败/无候选/低分 → needs_attention（字幕异常）。
        # skipped_existing 不算异常（本就有字幕）。
        got_subtitle = False
        has_error = False
        for outcome in batch:
            outcomes.append(outcome)
            if outcome.status == "downloaded" and outcome.subtitle_path:
                got_subtitle = True
            elif outcome.status in ("failed", "throttled", "no_candidate", "below_threshold"):
                has_error = True
            # quota_pending 不计失败，视频状态保持不变。
            _job_log(ctx, job_id, "download_result", _outcome_reason(outcome), {
                "video_path": outcome.video_path,
                "language": outcome.language,
                "status": outcome.status,
                "provider": outcome.provider,
                "score": outcome.score,
                "subtitle_path": outcome.subtitle_path,
                "detail": outcome.reason,
            })
            # 候选入库（人工挑选）。先查该视频对应的 DB id。
            with ctx.SessionLocal() as session:
                video_row = session.get(Video, video.id)
            if video_row and outcome.candidate_records:
                with ctx.SessionLocal() as session:
                    for cand in outcome.candidate_records:
                        exists = session.execute(
                            select(CandidateRow).where(
                                CandidateRow.video_id == video.id,
                                CandidateRow.language == outcome.language,
                                CandidateRow.provider == cand.provider,
                                CandidateRow.external_id == cand.external_id,
                            )
                        ).scalar_one_or_none()
                        if exists:
                            # 刷新评分（站点评分规则/间距可能变化）
                            exists.score = cand.score
                            exists.score_breakdown_json = cand.to_row(video.id)["score_breakdown_json"]
                        else:
                            session.add(CandidateRow(**cand.to_row(video.id)))
                    session.commit()
            if outcome.status == "downloaded" and outcome.subtitle_path:
                with ctx.SessionLocal() as session:
                    exists = session.execute(
                        select(Subtitle).where(
                            Subtitle.video_id == video.id,
                            Subtitle.language == outcome.language,
                            Subtitle.path == outcome.subtitle_path,
                        )
                    ).scalar_one_or_none()
                    if not exists:
                        session.add(Subtitle(
                            video_id=video.id,
                            language=outcome.language,
                            path=outcome.subtitle_path,
                            provider=outcome.provider,
                            score=outcome.score,
                        ))
                    session.commit()

        # 字幕异常回写：全部语言都没拿到且存在失败/限流/无候选/低分，标记需人工关注。
        # 任一语言下载成功则标记已有字幕（覆盖旧的异常状态）。
        with ctx.SessionLocal() as session:
            if got_subtitle:
                session.execute(update(Video).where(Video.id == video.id).values(status="has_subtitle"))
            elif has_error:
                # 单中文下，已有任意字幕（含历史英文字幕 / 内嵌轨）仍算有字幕，
                # 不因中文轮失败而降级为字幕异常。
                already_has = session.execute(
                    select(Subtitle.id).where(Subtitle.video_id == video.id).limit(1)
                ).first()
                row = session.get(Video, video.id)
                embedded = bool(row and (row.embedded_langs or "").strip())
                if not (already_has or embedded):
                    session.execute(update(Video).where(Video.id == video.id).values(status="needs_attention"))
            session.commit()

    downloaded = sum(o.status == "downloaded" for o in outcomes)
    # 未找到候选 / 评分不足也是本轮未拿到字幕，必须计入任务失败；
    # 否则整批 0 成功但全是 no_candidate 时会被误判为 SUCCESS。
    failed = sum(o.status in ("failed", "throttled", "no_candidate", "below_threshold")
                 for o in outcomes)
    pending = sum(o.status == "quota_pending" for o in outcomes)
    summary = {
        "total": total,
        "downloaded": downloaded,
        "failed": failed,
        "quota_pending": pending,
        "outcomes": [
            {
                "video_path": o.video_path, "language": o.language, "status": o.status,
                "provider": o.provider, "score": o.score, "reason": o.reason,
                "subtitle_path": o.subtitle_path,
            }
            for o in outcomes
        ],
    }
    if job_id:
        if failed > 0:
            state = "PARTIAL" if downloaded > 0 else "FAILED"
            error_code = "PARTIAL_FAILURE"
        elif pending > 0:
            # 即使一个都没下载，配额未处理也不是 FAILED。
            state, error_code = "PARTIAL", "QUOTA_PENDING"
        else:
            state, error_code = "SUCCESS", None
        summary_text = f"下载完成：成功 {downloaded} 个，失败 {failed} 个"
        if pending > 0:
            summary_text += f"，配额未处理 {pending} 个（这些视频仍是缺字幕，可稍后重新下载）"
        _job_log(ctx, job_id, "download_summary", summary_text,
                 {"total": total, "downloaded": downloaded, "failed": failed, "quota_pending": pending})
        set_job_state(ctx, job_id, state, 100,
                      error_code=error_code,
                      error_message=None if state == "SUCCESS" else summary_text)
    return summary
