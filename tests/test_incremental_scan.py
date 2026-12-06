"""增量扫描测试（S01–S14）。

每个用例对应 docs/增量扫描方案.md §11 测试矩阵的对应行。
解析部分 mock ctx.orchestrator().scan_videos，不真实调用 refine / MediaInfo。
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
