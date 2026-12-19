"""任务路由：创建下载任务、查询状态、SSE 实时进度、决策日志。"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import desc, func, select

from ...auth import require_user
from ...core.models import DecisionLog, Job, Video
from ...core.subliminal_adapter import TARGET_LANG
from ...worker.tasks import TaskContext
from ..deps import get_ctx

router = APIRouter(prefix="/api/jobs", tags=["jobs"], dependencies=[Depends(require_user)])


class DownloadRequest(BaseModel):
    video_ids: list[int]
    # 兼容字段：系统固定单中文，请求里的 languages 会被忽略。
    languages: list[str] | None = None
    source_job_id: int | None = None


@router.post("/download")
def create_download(payload: DownloadRequest, ctx: TaskContext = Depends(get_ctx)) -> dict:
    if not payload.video_ids:
        raise HTTPException(status_code=400, detail="video_ids 不能为空")
    # 系统固定为单中文：无论调用方传什么语言都收敛为中文。
    body: dict[str, Any] = {"video_ids": payload.video_ids, "languages": [TARGET_LANG]}
    if payload.source_job_id is not None:
        body["source_job_id"] = payload.source_job_id
    with ctx.SessionLocal() as session:
        missing_ids = list(session.execute(
            select(Video.id).where(Video.id.in_(payload.video_ids), Video.status == "missing")
        ).scalars().all())
        if missing_ids:
            raise HTTPException(status_code=400,
                                detail=f"视频文件失联，无法下载：{', '.join(map(str, missing_ids))}")
        job = Job(type="download_batch", payload_json=json.dumps(body), state="PENDING")
        session.add(job)
        session.commit()
        session.refresh(job)
    return {"job_id": job.id, "state": job.state}


@router.get("")
def list_jobs(ctx: TaskContext = Depends(get_ctx), limit: int = Query(default=30, le=200)) -> dict:
    with ctx.SessionLocal() as session:
        rows = session.execute(
            select(Job).order_by(desc(Job.id)).limit(limit)
        ).scalars().all()
    return {"items": [
        {
            "id": j.id, "type": j.type, "state": j.state, "progress": j.progress,
            "error_code": j.error_code, "error_message": j.error_message,
            "created_at": j.created_at.isoformat() + "Z" if j.created_at else None,
            "finished_at": j.finished_at.isoformat() + "Z" if j.finished_at else None,
        }
        for j in rows
    ]}


@router.get("/{job_id}")
def get_job(job_id: int, ctx: TaskContext = Depends(get_ctx)) -> dict:
    with ctx.SessionLocal() as session:
        job = session.get(Job, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {
            "id": job.id, "type": job.type, "state": job.state, "progress": job.progress,
            "error_code": job.error_code, "error_message": job.error_message,
            "created_at": job.created_at.isoformat() + "Z" if job.created_at else None,
            "finished_at": job.finished_at.isoformat() + "Z" if job.finished_at else None,
        }


def _decision_dict(r: DecisionLog) -> dict:
    return {
        "id": r.id,
        "step": r.step, "provider": r.provider, "language": r.language,
        "score": r.score, "reason": r.reason,
        "candidates": json.loads(r.candidate_json) if r.candidate_json else None,
        "latency_ms": r.latency_ms,
        "created_at": r.created_at.isoformat() + "Z" if r.created_at else None,
    }


@router.get("/{job_id}/decisions")
def job_decisions(job_id: int, ctx: TaskContext = Depends(get_ctx), limit: int = 200) -> dict:
    with ctx.SessionLocal() as session:
        # 取最近 limit 条，再按时间正序返回：大库扫描时也能看到最新的文件列表。
        rows = session.execute(
            select(DecisionLog).where(DecisionLog.job_id == job_id)
            .order_by(desc(DecisionLog.id)).limit(limit)
        ).scalars().all()
    return {"items": [_decision_dict(r) for r in reversed(rows)]}


@router.get("/{job_id}/events")
async def job_events(job_id: int, ctx: TaskContext = Depends(get_ctx)) -> StreamingResponse:
    """SSE 推送任务进度；任务结束后关闭。"""

    async def gen() -> AsyncGenerator[str, None]:
        last_state = None
        # 订阅时刻之后新增的决策日志才推送，避免重放历史（首屏由 HTTP 接口加载）。
        with ctx.SessionLocal() as session:
            last_decision_id = session.execute(
                select(func.coalesce(func.max(DecisionLog.id), 0))
                .where(DecisionLog.job_id == job_id)
            ).scalar_one()
        for _ in range(600):  # 最多 10 分钟
            with ctx.SessionLocal() as session:
                new_rows = session.execute(
                    select(DecisionLog).where(
                        DecisionLog.job_id == job_id, DecisionLog.id > last_decision_id
                    ).order_by(DecisionLog.id).limit(200)
                ).scalars().all()
                if new_rows:
                    last_decision_id = new_rows[-1].id
                    payload = {"items": [_decision_dict(r) for r in new_rows]}
                    yield f"event: job.decisions\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                job = session.get(Job, job_id)
                if not job:
                    yield 'event: error\ndata: {"detail":"任务不存在"}\n\n'
                    return
                snapshot = {"progress": job.progress, "state": job.state, "error_message": job.error_message}
                state_key = (snapshot["progress"], snapshot["state"])
                if state_key != last_state:
                    last_state = state_key
                    yield f"event: job.progress\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                if job.state in ("SUCCESS", "PARTIAL", "FAILED"):
                    yield f"event: job.done\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                    return
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
