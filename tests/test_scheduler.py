"""定时扫描调度器测试：cron 解析与到点触发。用注入的时钟，不依赖真实时间。"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from subangler.config import ConfigStore
from subangler.core.models import Job, MediaLibrary
from subangler.worker.scheduler import ScanScheduler, parse_scan_cron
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


@pytest.mark.parametrize("cron", [
    "0 3 * * MON",   # MON 是每周，_cron_hhmm 只接受 daily
    "0 3 * * SUN",
])
def test_cron_hhmm_rejects_weekly(cron):
    assert ScanScheduler._cron_hhmm(cron) is None


@pytest.mark.parametrize("cron,expected", [
    ("0 3 * * *", ("daily", 3, 0, None)),
    ("30 21 * * *", ("daily", 21, 30, None)),
    ("0 3 * * MON", ("weekly", 3, 0, 0)),
    ("0 3 * * SUN", ("weekly", 3, 0, 6)),
    ("0 3 * * 5", ("weekly", 3, 0, 5)),
    ("15 * * * *", ("hourly", 15, 0, None)),
    ("*/5 * * * *", ("every_n_minutes", 5, 0, None)),
])
def test_parse_scan_cron_valid(cron, expected):
    assert parse_scan_cron(cron) == expected


@pytest.mark.parametrize("cron", [
    "*/2 * * * *", "abc", "0 25 * * *", "0 3 * * BAD",
    "0 3 1 * *", "0 3 * 1 *", "0 3 * * 7", "5 3 * * * *",
])
def test_parse_scan_cron_invalid(cron):
    assert parse_scan_cron(cron) is None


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


def _jobs(ctx):
    with ctx.SessionLocal() as session:
        return session.execute(select(Job)).scalars().all()


def _finish_pending_jobs(ctx):
    """模拟 worker 取走并执行完 PENDING 任务，否则 enqueue_scan 会去重。"""
    with ctx.SessionLocal() as session:
        for job in session.execute(select(Job).where(Job.state == "PENDING")).scalars():
            job.state = "SUCCESS"
        session.commit()


def test_check_hourly_triggers_once_per_hour(ctx):
    _add_library(ctx, "15 * * * *")
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(day=29, hour=10, minute=15))
    scheduler._check()
    assert len(_jobs(ctx)) == 1
    scheduler._check()
    assert len(_jobs(ctx)) == 1
    _finish_pending_jobs(ctx)
    # 下一小时同一分钟再入队
    scheduler._now = _fixed_now(day=29, hour=11, minute=15)
    scheduler._check()
    assert len(_jobs(ctx)) == 2


def test_check_every_n_minutes_no_startup_trigger(ctx):
    _add_library(ctx, "*/5 * * * *")
    clock = {"t": datetime(2026, 11, 29, 3, 0)}
    scheduler = ScanScheduler(ctx, now_fn=lambda: clock["t"])
    scheduler._check()
    assert len(_jobs(ctx)) == 0  # 第一次只记时间
    clock["t"] = datetime(2026, 11, 29, 3, 4)
    scheduler._check()
    assert len(_jobs(ctx)) == 0
    clock["t"] = datetime(2026, 11, 29, 3, 5)
    scheduler._check()
    assert len(_jobs(ctx)) == 1
    _finish_pending_jobs(ctx)
    clock["t"] = datetime(2026, 11, 29, 3, 10)
    scheduler._check()
    assert len(_jobs(ctx)) == 2


def test_check_weekly_triggers_on_monday_only(ctx):
    _add_library(ctx, "0 3 * * MON")  # 2026-11-30 是周一
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(day=30, hour=3, minute=0))
    scheduler._check()
    assert len(_jobs(ctx)) == 1
    scheduler._check()
    assert len(_jobs(ctx)) == 1
    _finish_pending_jobs(ctx)
    # 下周一 03:00 再入队
    scheduler._now = _fixed_now(day=7, month=12, hour=3, minute=0)
    scheduler._check()
    assert len(_jobs(ctx)) == 2
    # 周二 03:00 不入队
    scheduler._now = _fixed_now(day=8, month=12, hour=3, minute=0)
    scheduler._check()
    assert len(_jobs(ctx)) == 2


def test_check_dedup_with_manual_pending_job(ctx):
    """已有手工触发的 PENDING 扫描任务时，到点不重复入队。"""
    lib_id = _add_library(ctx, "0 3 * * *")
    with ctx.SessionLocal() as session:
        session.add(Job(type="scan_library", state="PENDING",
                        payload_json=f'{{"library_id": {lib_id}}}'))
        session.commit()
    scheduler = ScanScheduler(ctx, now_fn=_fixed_now(hour=3, minute=0))
    scheduler._check()
    assert len(_jobs(ctx)) == 1
