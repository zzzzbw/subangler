"""定时扫描调度器测试：cron 解析与到点触发。用注入的时钟，不依赖真实时间。"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from subangler.config import ConfigStore
from subangler.core.models import Job, MediaLibrary
from subangler.worker.scheduler import ScanScheduler
from subangler.worker.tasks import TaskContext


@pytest.fixture
def ctx(tmp_path):
    store = ConfigStore(db_path=tmp_path / "app.db", secret_path=tmp_path / "secret.key")
    return TaskContext(db_path=str(tmp_path / "app.db"), config_store=store)


def _fixed_now(year=2026, month=11, day=29, hour=3, minute=0):
    return lambda: datetime(year, month, day, hour, minute)


@pytest.mark.parametrize("cron,expected", [
    ("0 3 * * *", (3, 0)),
    ("30 21 * * *", (21, 30)),
    ("5 0 * * *", (0, 5)),
    ("59 23 * * *", (23, 59)),
    # 仅解析分/时，星期字段被忽略
    ("0 3 * * MON", (3, 0)),
])
def test_cron_hhmm_valid(cron, expected):
    assert ScanScheduler._cron_hhmm(cron) == expected


@pytest.mark.parametrize("cron", [
    "",                 # 空
    "0 3 * *",          # 段数不足
    "0 3 * * * *",      # 段数过多
    "x 3 * * *",        # 分钟非数字
    "0 x * * *",        # 小时非数字
    "60 3 * * *",       # 分钟越界
    "0 24 * * *",       # 小时越界
])
def test_cron_hhmm_invalid(cron):
    assert ScanScheduler._cron_hhmm(cron) is None


def _add_library(ctx, cron="0 3 * * *", enabled=True):
    with ctx.SessionLocal() as session:
        lib = MediaLibrary(root_path="/media", name="TV", scan_cron=cron, enabled=enabled)
        session.add(lib)
        session.commit()
        return lib.id


def test_check_triggers_at_scheduled_time(ctx):
    lib_id = _add_library(ctx, "30 21 * * *")
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(hour=21, minute=30))

    scheduler._check()

    with ctx.SessionLocal() as session:
        jobs = session.execute(select(Job)).scalars().all()
        assert len(jobs) == 1
        assert jobs[0].type == "scan_library"
        assert jobs[0].state == "PENDING"
        assert '"library_id": ' + str(lib_id) in jobs[0].payload_json


def test_check_skips_when_time_not_match(ctx):
    _add_library(ctx, "0 3 * * *")
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(hour=10, minute=0))

    scheduler._check()

    with ctx.SessionLocal() as session:
        assert session.execute(select(Job)).scalars().all() == []


def test_check_deduplicates_same_minute(ctx):
    _add_library(ctx, "0 3 * * *")
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(hour=3, minute=0))

    scheduler._check()
    scheduler._check()  # 同一分钟再次检查，不应重复建任务

    with ctx.SessionLocal() as session:
        assert len(session.execute(select(Job)).scalars().all()) == 1


def test_check_skips_disabled_library(ctx):
    _add_library(ctx, "0 3 * * *", enabled=False)
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(hour=3, minute=0))

    scheduler._check()

    with ctx.SessionLocal() as session:
        assert session.execute(select(Job)).scalars().all() == []


def test_check_skips_invalid_cron(ctx):
    _add_library(ctx, "invalid cron")
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(hour=3, minute=0))

    scheduler._check()  # 不应抛异常

    with ctx.SessionLocal() as session:
        assert session.execute(select(Job)).scalars().all() == []
