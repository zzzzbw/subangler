"""ChineseSubFinder 兼容接口（只实现 POST /api/v1/add-job，供 NAS-TOOLS 2.9.1 调用）。

鉴权独立于会话 Cookie：Authorization: Bearer <compat.csuf_api_key>。
响应约定：业务失败也返回 200 + JSON message（上游只认 200+body）；400/401/500 只用于请求错误与异常。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from ...config import get_config_store
from ...core.models import BridgeRequest, Job, MediaLibrary
from ...core.subliminal_adapter import is_path_included
from ...worker.tasks import TaskContext
from ..deps import get_ctx

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["compat"])
# 设置页查询接口走会话 Cookie 鉴权（main.py 中间件对 /api/ 统一拦截），不放 /api/v1 前缀。
requests_router = APIRouter(prefix="/api/compat", tags=["compat"])

MSG_UNAUTHORIZED = "unauthorized"
MSG_EMPTY_PATH = "physical_video_file_full_path is empty"
MSG_NOT_FOUND = "physical video file not found"
MSG_NOT_IN_LIBRARY = "path is not under any media library"
MSG_EXCLUDED = "path is excluded by library rules"
MSG_BLURAY = "bluray directory is not supported yet"
MSG_DUPLICATE = "job is already in queue"
MSG_BLURAY_RESULT = "bluray"

# bridge_request 最多保留的条数（超出删除最旧的）。
BRIDGE_REQUEST_KEEP = 200


def _record_bridge_request(ctx: TaskContext, *, raw: str = "", path: str = "",
                           video_type: int | None = None, is_bluray: bool = False,
                           result: str, message: str | None = None,
                           job_id: int | None = None) -> None:
    """记录一次 add-job 请求（含被拒的），并裁剪到最近 BRIDGE_REQUEST_KEEP 条。

    写库失败只记日志，绝不影响已构造好的上游响应。
    """
    try:
        with ctx.SessionLocal() as session:
            session.add(BridgeRequest(
                raw_path=raw or "", resolved_path=path or "", video_type=video_type,
                is_bluray=bool(is_bluray), result=result, message=message, job_id=job_id,
            ))
            session.commit()
            session.execute(
                text("DELETE FROM bridge_request WHERE id NOT IN "
                     "(SELECT id FROM bridge_request ORDER BY id DESC LIMIT :keep)"),
                {"keep": BRIDGE_REQUEST_KEEP},
            )
            session.commit()
    except Exception:
        logger.exception("csf add-job: 记录 bridge_request 失败")


def normalize_path(raw: str) -> str:
    """统一分隔符并折叠 // 与 ..，不解析符号链接。"""
    value = str(raw).strip().replace("\\", "/")
    return os.path.normpath(value).replace("\\", "/")


def apply_path_map(path: str, rules: list[dict]) -> str:
    """按最长前缀替换一次；from 必须落在路径边界（等于或后接 /）。"""
    candidates: list[tuple[str, str]] = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        frm_raw, to_raw = rule.get("from"), rule.get("to")
        if not isinstance(frm_raw, str) or not isinstance(to_raw, str):
            continue
        if not frm_raw.strip() or not to_raw.strip():
            continue
        frm = normalize_path(frm_raw).rstrip("/")
        to = normalize_path(to_raw).rstrip("/")
        if not frm or not to:
            continue
        candidates.append((frm, to))
    matched = [item for item in candidates if path == item[0] or path.startswith(item[0] + "/")]
    if not matched:
        return path
    frm, to = max(matched, key=lambda item: len(item[0]))
    return normalize_path(to + path[len(frm):])


def match_library(
    path: str, libs: list[tuple[int, str, str, int, str]]
) -> tuple[int, str, str, int, str] | None:
    """多库命中取最长根；Windows 下用 normcase 比较，Linux 原样。"""
    def comparable(p: str) -> str:
        # normcase 在 Windows 上会把 / 转成 \ 并转小写；统一回 / 才能做边界判断。
        return os.path.normcase(p).replace("\\", "/")

    matched = []
    for lib in libs:
        _id, _name, root, depth, patterns = lib
        norm_root = comparable(normalize_path(root).rstrip("/"))
        norm_path = comparable(path)
        if norm_path == norm_root or norm_path.startswith(norm_root + "/"):
            matched.append(lib)
    if not matched:
        return None
    return max(matched, key=lambda lib: len(normalize_path(lib[2]).rstrip("/")))


async def _handle_add_job(request: Request, ctx: TaskContext) -> tuple[JSONResponse, dict[str, Any]]:
    """处理 add-job 的业务逻辑；返回 (响应, 请求记录信息) 由外层统一落库。"""
    # record 汇总本次结果，每个分支只更新 result/message/job_id，路径类字段在解析后补。
    record: dict[str, Any] = {
        "raw": "", "path": "", "video_type": None, "is_bluray": False,
        "result": "bad_request", "message": None, "job_id": None,
    }
    try:
        store = get_config_store()
        enabled = bool(store.get("compat.csuf_enabled"))
        key = str(store.get_secret("compat.csuf_api_key") or "")
        auth = request.headers.get("authorization", "")
        parts = auth.split(None, 1)
        scheme = parts[0].lower() if parts else ""
        token = parts[1] if len(parts) == 2 else ""
        if (not enabled or not key or scheme != "bearer"
                or not secrets.compare_digest(token.encode(), key.encode())):
            logger.info("csf add-job unauthorized")
            record.update(result="unauthorized", message=MSG_UNAUTHORIZED)
            return JSONResponse(status_code=401, content={"message": MSG_UNAUTHORIZED}), record

        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            record.update(message="invalid json body")
            return JSONResponse(status_code=400, content={"message": "invalid json body"}), record

        raw = body.get("physical_video_file_full_path")
        if not isinstance(raw, str) or not raw.strip():
            record.update(message=MSG_EMPTY_PATH)
            return JSONResponse(status_code=400, content={"message": MSG_EMPTY_PATH}), record
        is_bluray = bool(body.get("is_bluray") or False)
        vt = body.get("video_type")
        video_type = vt if isinstance(vt, int) and not isinstance(vt, bool) else 0
        pr = body.get("task_priority_level")
        priority = pr if isinstance(pr, int) and not isinstance(pr, bool) else 3
        record.update(raw=raw, video_type=video_type, is_bluray=is_bluray)

        raw_clean = normalize_path(raw)
        rules = store.get("compat.csuf_path_map") or []
        if not isinstance(rules, list):
            rules = []
        path = apply_path_map(raw_clean, rules)
        record["path"] = path

        # D3：蓝光伪 .mp4（路径本身不存在、去掉扩展名是目录）直接拒绝。
        if is_bluray and path.lower().endswith(".mp4") and not os.path.isfile(path) \
                and os.path.isdir(path[:-4]):
            logger.info("csf add-job bluray rejected: %s", path)
            record.update(result=MSG_BLURAY_RESULT, message=MSG_BLURAY)
            return JSONResponse(status_code=200,
                                content={"message": MSG_BLURAY, "detail": path[:-4]}), record

        if not os.path.isfile(path):
            logger.info("csf add-job file not found: %s", path)
            detail = path
            if not rules:
                detail = (path + "；未配置路径映射，请检查 NAS-TOOLS 的本地/远程路径"
                          "或 sub-angler 的 compat.csuf_path_map")
            record.update(result="not_found", message=MSG_NOT_FOUND)
            return JSONResponse(status_code=200,
                                content={"message": MSG_NOT_FOUND, "detail": detail}), record

        with ctx.SessionLocal() as session:
            libs = [
                (lib.id, lib.name or "", lib.root_path, lib.scan_depth, lib.exclude_patterns or "[]")
                for lib in session.execute(select(MediaLibrary)).scalars().all()
            ]
        lib = match_library(path, libs)
        if lib is None:
            logger.info("csf add-job path not in library: %s", path)
            record.update(result="not_in_library", message=MSG_NOT_IN_LIBRARY)
            return JSONResponse(status_code=200,
                                content={"message": MSG_NOT_IN_LIBRARY, "detail": path}), record
        _id, lib_name, root, depth, patterns_json = lib
        try:
            patterns = json.loads(patterns_json)
            if not isinstance(patterns, list):
                patterns = []
        except (ValueError, TypeError):
            patterns = []
        if not is_path_included(root, path, scan_depth=depth, exclude_patterns=patterns):
            logger.info("csf add-job path excluded by library rules: %s (%s)", path, lib_name)
            record.update(result="excluded", message=MSG_EXCLUDED)
            return JSONResponse(status_code=200,
                                content={"message": MSG_EXCLUDED, "detail": lib_name or root}), record

        # 入队去重 + 新建（同一 session）。
        with ctx.SessionLocal() as session:
            active = session.execute(
                select(Job).where(
                    Job.type == "csf_add_job",
                    Job.state.in_(("PENDING", "RUNNING"))
                ).order_by(Job.id)
            ).scalars().all()
            for job in active:
                try:
                    payload = json.loads(job.payload_json or "{}")
                except (ValueError, TypeError):
                    continue
                if isinstance(payload, dict) and payload.get("path") == path:
                    record.update(result="deduplicated", message=MSG_DUPLICATE, job_id=job.id)
                    return JSONResponse(status_code=200, content={
                        "job_id": str(job.id), "message": MSG_DUPLICATE,
                    }), record
            job = Job(type="csf_add_job", payload_json=json.dumps({
                "path": path, "raw_path": raw_clean, "library_id": _id,
                "video_type": video_type, "is_bluray": False, "priority": priority,
                "source": "nastools",
            }, ensure_ascii=False), state="PENDING")
            session.add(job)
            session.commit()
            session.refresh(job)
            record.update(result="queued", message="ok", job_id=job.id)
            return JSONResponse(status_code=200, content={
                "job_id": str(job.id), "message": "ok",
            }), record
    except Exception as exc:
        logger.exception("csf add-job internal error")
        record.update(result="internal_error", message=f"internal error: {type(exc).__name__}")
        return JSONResponse(status_code=500,
                            content={"message": f"internal error: {type(exc).__name__}"}), record


@router.post("/add-job")
async def add_job(request: Request, ctx: TaskContext = Depends(get_ctx)) -> Any:
    response, record = await _handle_add_job(request, ctx)
    _record_bridge_request(
        ctx, raw=record["raw"], path=record["path"], video_type=record["video_type"],
        is_bluray=record["is_bluray"], result=record["result"],
        message=record["message"], job_id=record["job_id"],
    )
    return response


@requests_router.get("/requests")
def list_bridge_requests(limit: int = 20, ctx: TaskContext = Depends(get_ctx)) -> Any:
    """设置页「最近对接请求」：返回最近的 add-job 请求（含被拒的）。

    会话鉴权由 main.py 中间件对 /api/ 前缀统一处理；时间带 Z 标记避免前端时差。
    """
    limit = max(1, min(limit, 200))
    with ctx.SessionLocal() as session:
        rows = session.execute(
            select(BridgeRequest).order_by(BridgeRequest.id.desc()).limit(limit)
        ).scalars().all()
        items = []
        for r in rows:
            created = r.created_at.isoformat() + "Z" if r.created_at else None
            items.append({
                "id": r.id,
                "created_at": created,
                "raw_path": r.raw_path,
                "resolved_path": r.resolved_path,
                "video_type": r.video_type,
                "is_bluray": bool(r.is_bluray),
                "result": r.result,
                "message": r.message,
                "job_id": r.job_id,
            })
    return {"items": items}
