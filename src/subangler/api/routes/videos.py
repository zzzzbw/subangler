"""视频列表路由：分页、模糊搜索与按字幕状态筛选。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, exists, func, or_, select

from ...auth import require_user
from ...core.models import Subtitle, Video
from ...core.subliminal_adapter import TARGET_LANG, TARGET_LANG_PREFIXES
from ...worker.tasks import TaskContext
from ..deps import get_ctx

router = APIRouter(prefix="/api/videos", tags=["videos"], dependencies=[Depends(require_user)])

# 前端筛选标签 -> 后端实际状态集合。
# 视频状态：scanned / has_subtitle / embedded_subtitle / needs_attention / missing（文件失联）；
# pending / failed 是历史幻影值，后端从不写入，仅旧库数据可能残留。
_STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "missing": ("missing",),
    "needs_attention": ("needs_attention",),
    # 「已有字幕」= 内嵌轨已有 或 外挂文件已有；另提供两个细分筛选。
    "has_subtitle": ("has_subtitle", "embedded_subtitle"),
    "embedded": ("embedded_subtitle",),
    "external": ("has_subtitle",),
}


def _has_subtitle_lang(lang: str):
    """外挂字幕文件：语言代码以 lang 开头；zh 另兼容 zho/yue。"""
    terms = [Subtitle.language.like(f"{lang}%")]
    if lang == TARGET_LANG:
        terms.append(Subtitle.language.in_(("zho", "yue")))
    return exists(select(Subtitle.id).where(Subtitle.video_id == Video.id, or_(*terms)))


def _has_embedded_lang(lang: str):
    """内嵌字幕轨：embedded_langs 逗号分隔，token 以 lang 开头；zh 另兼容 zho/yue。"""
    langs = func.coalesce(Video.embedded_langs, "")
    prefixes = TARGET_LANG_PREFIXES if lang == TARGET_LANG else (lang,)
    return or_(*(
        or_(langs.like(f"{p}%"), langs.like(f"%,{p}%"))
        for p in prefixes
    ))


def _missing_lang_condition(lang: str):
    """缺某语言 = 既无该语言外挂字幕文件，也无该语言内嵌轨；失联视频不算缺字幕。"""
    return and_(~_has_subtitle_lang(lang), ~_has_embedded_lang(lang), Video.status != "missing")


def _status_condition(status: str | None):
    if not status:
        return None
    if status == "missing_zh":
        return _missing_lang_condition(TARGET_LANG)
    group = _STATUS_GROUPS.get(status)
    if group:
        return Video.status.in_(group)
    return Video.status == status


@router.get("/stats")
def video_stats(ctx: TaskContext = Depends(get_ctx)) -> dict:
    """全库字幕统计（不截断），口径与总览页原先前端计算一致。"""
    has_zh = or_(_has_subtitle_lang(TARGET_LANG), _has_embedded_lang(TARGET_LANG))
    with ctx.SessionLocal() as session:
        total = session.execute(select(func.count()).select_from(Video)).scalar_one()
        has_subtitle = session.execute(
            select(func.count()).select_from(Video).where(has_zh)
        ).scalar_one()
        embedded = session.execute(
            select(func.count()).select_from(Video).where(_has_embedded_lang(TARGET_LANG))
        ).scalar_one()
        scanned = session.execute(
            select(func.count()).select_from(Video).where(Video.status == "scanned")
        ).scalar_one()
        needs_attention = session.execute(
            select(func.count()).select_from(Video).where(Video.status.in_(("needs_attention", "failed")))
        ).scalar_one()
        missing_files = session.execute(
            select(func.count()).select_from(Video).where(Video.status == "missing")
        ).scalar_one()
    missing = total - has_subtitle - missing_files
    return {
        "total": total,
        "has_subtitle": has_subtitle,
        "missing_files": missing_files,
        "needs_attention": needs_attention,
        "embedded": embedded,
        "scanned": scanned,
        "missing_zh": missing,
        "coverage": round(has_subtitle / total * 100) if total else 0,
    }


@router.get("/options")
def video_options(ctx: TaskContext = Depends(get_ctx)) -> dict:
    """轻量视频选项列表（供下拉框使用，不查询字幕明细）。"""
    with ctx.SessionLocal() as session:
        rows = session.execute(
            select(Video.id, Video.title, Video.path, Video.episode)
            .where(Video.status != "missing").order_by(Video.id)
        ).all()
    return {
        "items": [
            {"id": r.id, "title": r.title, "path": r.path, "episode": r.episode}
            for r in rows
        ]
    }


@router.get("")
def list_videos(
    ctx: TaskContext = Depends(get_ctx),
    library_id: int | None = None,
    status: str | None = None,
    q: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
) -> dict:
    """返回分页视频列表。

    - q：对标题和路径做模糊匹配（大小写不敏感）。
    - page / page_size：分页参数。
    - total：符合筛选条件的记录总数（非当页条数）。
    """
    keyword = (q or "").strip()
    size = page_size
    conditions = []
    if library_id:
        conditions.append(Video.library_id == library_id)
    status_cond = _status_condition(status)
    if status_cond is not None:
        conditions.append(status_cond)
    if keyword:
        pattern = f"%{keyword}%"
        conditions.append(or_(Video.title.ilike(pattern), Video.path.ilike(pattern)))

    with ctx.SessionLocal() as session:
        count_stmt = select(func.count()).select_from(Video)
        stmt = select(Video)
        for cond in conditions:
            count_stmt = count_stmt.where(cond)
            stmt = stmt.where(cond)
        total = session.execute(count_stmt).scalar_one()
        videos = session.execute(
            stmt.order_by(Video.id).offset((page - 1) * size).limit(size)
        ).scalars().all()
        ids = [v.id for v in videos]
        subs = session.execute(
            select(Subtitle).where(Subtitle.video_id.in_(ids))
        ).scalars().all() if ids else []
    by_video: dict[int, list[dict]] = {}
    for sub in subs:
        by_video.setdefault(sub.video_id, []).append({
            "language": sub.language, "provider": sub.provider, "score": sub.score,
            "path": sub.path, "is_manual": sub.is_manual,
        })
    return {
        "items": [
            {
                "id": v.id, "library_id": v.library_id, "path": v.path,
                "title": v.title, "year": v.year, "season": v.season, "episode": v.episode,
                "status": v.status, "fps": v.fps,
                "embedded_langs": v.embedded_langs,
                "subtitles": by_video.get(v.id, []),
            }
            for v in videos
        ],
        "total": total,
        "page": page,
        "page_size": size,
        "pages": (total + size - 1) // size,
    }
