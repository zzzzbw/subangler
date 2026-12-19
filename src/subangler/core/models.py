"""领域模型（SQLAlchemy ORM）。

建全部表，表结构见设计方案第 4 节。
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    inspect,
    text,
)
from sqlalchemy.orm import declarative_base

Base = declarative_base()

# 新建媒体库的默认扫描参数（ORM 列默认与 API 入参默认共用，避免两处漂移）。
DEFAULT_SCAN_CRON = "0 3 * * *"
DEFAULT_SCAN_DEPTH = 3


class MediaLibrary(Base):
    __tablename__ = "media_library"

    id = Column(Integer, primary_key=True, autoincrement=True)
    root_path = Column(String(512), nullable=False, unique=True)
    name = Column(String(128), nullable=False, default="")
    scan_cron = Column(String(64), nullable=False, default=DEFAULT_SCAN_CRON)
    scan_depth = Column(Integer, nullable=False, default=DEFAULT_SCAN_DEPTH)
    # JSON 数组字符串：glob 规则，如 ["*sample*", "*/@eaDir/*"]，命中路径则跳过。
    exclude_patterns = Column(Text, nullable=False, default="[]", server_default="[]")
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    last_scan_at = Column(DateTime, nullable=True)
    last_scan_json = Column(Text, nullable=True)


class Video(Base):
    __tablename__ = "video"
    __table_args__ = (UniqueConstraint("library_id", "path", name="uq_video_library_path"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    library_id = Column(Integer, ForeignKey("media_library.id"), nullable=False, index=True)
    path = Column(String(1024), nullable=False)
    title = Column(String(256), nullable=True)
    year = Column(Integer, nullable=True)
    season = Column(Integer, nullable=True)
    episode = Column(Integer, nullable=True)
    video_hash = Column(String(64), nullable=True, index=True)
    fps = Column(String(32), nullable=True)
    embedded_langs = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default="scanned", index=True)
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())
    # 文件指纹（增量扫描）：三项全等才算「文件未变」。历史行为 NULL，首次升级补写。
    mtime_ns = Column(Integer, nullable=True)
    file_size = Column(Integer, nullable=True)
    refine_ver = Column(Integer, nullable=True)


class Subtitle(Base):
    __tablename__ = "subtitle"
    __table_args__ = (UniqueConstraint("video_id", "language", "hash", name="uq_subtitle_dedup"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    video_id = Column(Integer, ForeignKey("video.id"), nullable=False, index=True)
    language = Column(String(16), nullable=False)
    path = Column(String(1024), nullable=False)
    provider = Column(String(64), nullable=True)
    hash = Column(String(64), nullable=True)
    score = Column(Integer, nullable=True)
    is_manual = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class Job(Base):
    __tablename__ = "job"

    id = Column(Integer, primary_key=True, autoincrement=True)
    type = Column(String(64), nullable=False, index=True)
    payload_json = Column(Text, nullable=False, default="{}")
    state = Column(String(32), nullable=False, default="PENDING", index=True)
    progress = Column(Integer, nullable=False, default=0)
    error_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    idempotency_key = Column(String(256), nullable=True, unique=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    finished_at = Column(DateTime, nullable=True)


class QuotaLedger(Base):
    __tablename__ = "quota_ledger"
    __table_args__ = (UniqueConstraint("provider", "day", "action", name="uq_quota_day_action"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(64), nullable=False)
    day = Column(String(10), nullable=False)
    action = Column(String(16), nullable=False)
    count = Column(Integer, nullable=False, default=0)
    remaining = Column(Integer, nullable=True)
    reset_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class DecisionLog(Base):
    __tablename__ = "decision_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(Integer, ForeignKey("job.id"), nullable=True, index=True)
    video_id = Column(Integer, ForeignKey("video.id"), nullable=True, index=True)
    step = Column(String(64), nullable=False)
    provider = Column(String(64), nullable=True)
    language = Column(String(16), nullable=True)  # 决策所属语言（系统固定单中文 zh），避免前端靠顺序猜测
    candidate_json = Column(Text, nullable=True)
    score = Column(Integer, nullable=True)
    reason = Column(Text, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class ProviderHealth(Base):
    __tablename__ = "provider_health"

    provider = Column(String(64), primary_key=True)
    state = Column(String(16), nullable=False, default="OK")  # OK | THROTTLED（熔断冷却）| WAITING（配额等待，仅自建源）
    fail_count = Column(Integer, nullable=False, default=0)
    cooldown_until = Column(DateTime, nullable=True)
    wait_until = Column(DateTime, nullable=True)  # 配额等待恢复时间；仅自建源写入
    last_check = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class CandidateRow(Base):
    """待人工挑选的字幕候选。下载地址有时效，只存 external_id，安装时由 Provider 重新解析。"""

    __tablename__ = "candidate"
    __table_args__ = (UniqueConstraint("video_id", "language", "provider", "external_id", name="uq_candidate"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    video_id = Column(Integer, ForeignKey("video.id"), nullable=False, index=True)
    language = Column(String(16), nullable=False)
    provider = Column(String(64), nullable=False)
    external_id = Column(String(256), nullable=False)
    release_name = Column(String(512), nullable=False, default="")
    fps = Column(String(32), nullable=True)
    hearing_impaired = Column(Boolean, nullable=True)
    score = Column(Integer, nullable=False, default=0)
    score_breakdown_json = Column(Text, nullable=True)
    extra_json = Column(Text, nullable=True)
    subtype = Column(String(64), nullable=True)
    lang_desc = Column(String(128), nullable=True)
    status = Column(String(16), nullable=False, default="pending", index=True)  # pending | installed | ignored
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class BridgeRequest(Base):
    """NAS-TOOLS 兼容接口的每次 add-job 请求（含被拒的），供设置页展示排障。"""

    __tablename__ = "bridge_request"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    raw_path = Column(String(1024), nullable=False, default="")
    resolved_path = Column(String(1024), nullable=False, default="")
    video_type = Column(Integer, nullable=True)
    is_bluray = Column(Boolean, nullable=False, default=False)
    result = Column(String(32), nullable=False)  # queued | deduplicated | not_found | not_in_library | excluded | bad_request | unauthorized | bluray
    message = Column(Text, nullable=True)
    job_id = Column(Integer, ForeignKey("job.id"), nullable=True)


def ensure_schema(engine) -> None:
    """在 create_all 之后补齐新增列，保证已有数据库升级不丢数据。

    SQLAlchemy 的 create_all 只建缺失的表，不会给已有表 ALTER 加列，
    因此每次启动需显式检查 media_library 的新增字段。
    """
    inspector = inspect(engine)
    if "media_library" not in inspector.get_table_names():
        return
    columns = {c["name"] for c in inspector.get_columns("media_library")}
    if "exclude_patterns" not in columns:
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE media_library ADD COLUMN exclude_patterns TEXT NOT NULL DEFAULT '[]'"
            ))

    # 决策日志补 language 列：历史行保持 NULL，前端仍按候选/顺序推断；新行落真实语言。
    tables = set(inspector.get_table_names())
    if "decision_log" in tables:
        log_columns = {c["name"] for c in inspector.get_columns("decision_log")}
        if "language" not in log_columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE decision_log ADD COLUMN language VARCHAR(16)"))

    # provider_health 补 wait_until 列：配额等待恢复时间（幂等）。
    if "provider_health" in tables:
        health_columns = {c["name"] for c in inspector.get_columns("provider_health")}
        if "wait_until" not in health_columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE provider_health ADD COLUMN wait_until DATETIME"))

    # 增量扫描：video 补三列指纹，media_library 补两列上次扫描信息（幂等）。
    if "video" in tables:
        video_columns = {c["name"] for c in inspector.get_columns("video")}
        for name, ddl in (
            ("mtime_ns", "mtime_ns INTEGER"),
            ("file_size", "file_size INTEGER"),
            ("refine_ver", "refine_ver INTEGER"),
        ):
            if name not in video_columns:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE video ADD COLUMN {ddl}"))

    if "media_library" in tables:
        lib_columns = {c["name"] for c in inspector.get_columns("media_library")}
        for name, ddl in (
            ("last_scan_at", "last_scan_at DATETIME"),
            ("last_scan_json", "last_scan_json TEXT"),
        ):
            if name not in lib_columns:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE media_library ADD COLUMN {ddl}"))

    # 历史数据：旧版把「内嵌字幕轨」也标成 has_subtitle，与外挂字幕语义混用。
    # 属于幂等兜底（条件只会命中当前逻辑不会产生的新状态），保留在每次启动执行。
    # 将「仅内嵌、无外挂字幕文件记录」的视频改为 embedded_subtitle；幂等，可每次启动执行。
    if "video" in tables and "subtitle" in tables:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE video SET status = 'embedded_subtitle' "
                "WHERE status = 'has_subtitle' "
                "AND embedded_langs IS NOT NULL AND embedded_langs != '' "
                "AND id NOT IN (SELECT DISTINCT video_id FROM subtitle)"
            ))
