"""任务处理：scan_library 与 download_batch。

任务状态机 PENDING -> RUNNING -> SUCCESS/PARTIAL/FAILED/SKIPPED，
幂等键 (video_id, language, provider_set_version) 防止重复落盘。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import create_engine, event, select, update
from sqlalchemy.orm import sessionmaker

from ..config import ConfigStore
from ..core.models import Base, CandidateRow, DecisionLog, Job, MediaLibrary, Subtitle, Video, ensure_schema
from ..core.orchestrator import DownloadOutcome, DownloadOrchestrator, OrchestratorConfig
from ..core.quota import QuotaManager, _now as utcnow_naive
from ..core.subliminal_adapter import SubliminalKernel
from ..providers.custom.factory import build_custom_providers

logger = logging.getLogger(__name__)

ProgressCB = Callable[[int, str], None]


def make_engine(db_path: str):
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _):  # type: ignore[no-untyped-def]
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    ensure_schema(engine)
    return engine


@dataclass
class TaskContext:
    db_path: str
    config_store: ConfigStore

    def __post_init__(self) -> None:
        self.engine = make_engine(self.db_path)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.quota = QuotaManager(self.db_path)

    def close(self) -> None:
        """释放进程级上下文持有的数据库连接池。"""
        self.engine.dispose()
        self.quota.engine.dispose()

    def orchestrator(self, progress: ProgressCB | None = None, job_id: int | None = None) -> DownloadOrchestrator:
        store = self.config_store
        enabled = list(store.get("providers.enabled") or [])
        # 系统固定为单中文：只跑中文轮，不请求英文、不产生英文字幕与英文日志。
        # 历史英文字幕文件保留不动，状态仍按"有字幕"处理。
        cfg = OrchestratorConfig(
            languages=["zh"],
            min_score=60 if store.get("providers.min_score") in (None, "") else int(store.get("providers.min_score")),
            providers=enabled,
            selection_mode=str(store.get("providers.selection_mode") or "score"),
            provider_order=list(store.get("providers.priority") or []),
            skip_existing=bool(store.get("output.skip_existing")),
            single_file=False,
            rate_limits=dict(store.get("providers.rate_limit") or {}),
            provider_endpoints=dict(store.get("providers.endpoints") or {}),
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
    if outcome.status == "failed":
        return f"下载失败：{outcome.reason}" if outcome.reason else "下载失败"
    return outcome.reason or outcome.status


def run_scan_library(ctx: TaskContext, library_id: int, job_id: int | None = None,
                     progress: ProgressCB | None = None) -> dict[str, Any]:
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
    orch = ctx.orchestrator(progress, job_id=job_id)
    videos = orch.scan_library(root, scan_depth=scan_depth, exclude_patterns=exclude_patterns)

    # 已有外挂字幕记录的视频，重扫时不能被改回 scanned；外挂字幕优先于内嵌轨判定。
    skip_existing = bool(ctx.config_store.get("output.skip_existing"))
    added = 0
    updated = 0
    with ctx.SessionLocal() as session:
        external_ids = set(session.execute(
            select(Subtitle.video_id).where(
                Subtitle.video_id.in_(select(Video.id).where(Video.library_id == library_id))
            )
        ).scalars().all())
        for info in videos:
            path = info.get("path") or str(Path(root) / info["name"])
            existing = session.execute(select(Video).where(Video.library_id == library_id, Video.path == path)).scalar_one_or_none()
            has_external = bool(existing and existing.id in external_ids)
            has_embedded = bool(info.get("subtitle_languages"))
            status = (
                "has_subtitle" if has_external
                else "embedded_subtitle" if (skip_existing and has_embedded)
                else "scanned"
            )
            vals = {
                "title": info.get("title"),
                "year": info.get("year"),
                "season": info.get("season"),
                "episode": info.get("episode"),
                "video_hash": (info.get("hashes") or {}).get("opensubtitles"),
                "fps": str(info.get("frame_rate") or "") or None,
                "embedded_langs": ",".join(info.get("subtitle_languages") or []) or None,
                "status": status,
            }
            if existing:
                for k, v in vals.items():
                    setattr(existing, k, v)
                updated += 1
            else:
                session.add(Video(library_id=library_id, path=path, **vals))
                added += 1
        session.commit()
    if job_id:
        set_job_state(ctx, job_id, "SUCCESS", 100)
    logger.info("scan library %s done: added=%d updated=%d", library_id, added, updated)
    return {"added": added, "updated": updated, "total": len(videos)}


def run_download_batch(ctx: TaskContext, video_ids: list[int], languages: list[str] | None = None,
                       job_id: int | None = None, progress: ProgressCB | None = None) -> dict[str, Any]:
    orch = ctx.orchestrator(progress, job_id=job_id)
    # 系统固定为单中文：忽略调用方传入的语言列表，始终只下载中文。
    orch.config.languages = ["zh"]

    outcomes: list[DownloadOutcome] = []
    with ctx.SessionLocal() as session:
        videos = [session.get(Video, vid) for vid in video_ids]
        videos = [v for v in videos if v]

    total = len(videos)
    for idx, video in enumerate(videos):
        if progress:
            progress(int(idx / max(total, 1) * 100), f" downloading {video.path}")
        # "已有外挂字幕"以数据库 Subtitle 表为准：下载阶段 Subliminal 单视频扫描
        # 不会把同名字幕文件关联到 Video，video.subtitle_languages 通常为空。
        with ctx.SessionLocal() as session:
            existing_langs = {
                str(row[0]) for row in session.execute(
                    select(Subtitle.language).where(Subtitle.video_id == video.id)
                ).all()
            }
        batch = orch.download_video(video.path, existing_languages=existing_langs)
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
    failed = sum(o.status in ("failed", "throttled") for o in outcomes)
    summary = {
        "total": total,
        "downloaded": downloaded,
        "failed": failed,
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
        state = "SUCCESS" if failed == 0 else ("PARTIAL" if downloaded > 0 else "FAILED")
        summary_text = f"下载完成：成功 {downloaded} 个，失败 {failed} 个"
        _job_log(ctx, job_id, "download_summary", summary_text,
                 {"total": total, "downloaded": downloaded, "failed": failed})
        # error_message 只承载真正的异常信息；成功任务的统计值走决策日志，不显示成红色报错。
        set_job_state(ctx, job_id, state, 100,
                      error_code=None if failed == 0 else "PARTIAL_FAILURE",
                      error_message=None if state == "SUCCESS" else summary_text)
    return summary
