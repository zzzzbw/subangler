"""SQLite 引擎与时间工具：全项目只在此处定义连接参数与 PRAGMA 口径。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine


def make_engine(db_path: str | Path) -> Engine:
    """创建 SQLite 引擎，统一开启 WAL、忙等待与外键约束。"""
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _):  # type: ignore[no-untyped-def]
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


def utcnow_naive() -> datetime:
    """naive UTC，与 SQLite DateTime 列一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)
