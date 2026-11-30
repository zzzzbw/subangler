"""配额记账、滑动窗口限速、配额等待与熔断测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from subangler.config import RateLimit
from subangler.core.db import utcnow_naive
from subangler.core.quota import QuotaManager


@pytest.fixture
def quota(tmp_path):
    return QuotaManager(db_path=str(tmp_path / "q.db"), failure_threshold=3, default_cooldown_minutes=1)


def test_failure_trips_circuit_breaker(quota):
    assert quota.is_available("p1")[0] is True
    quota.record_failure("p1")
    quota.record_failure("p1")
    assert quota.is_available("p1")[0] is True
    tripped = quota.record_failure("p1")
    assert tripped is True
    ok, reason = quota.is_available("p1")
    assert ok is False
    assert "冷却" in reason


def test_success_resets_health(quota):
    quota.record_failure("p2")
    quota.record_success("p2")
    h = quota.health("p2")
    assert h.state == "OK"
    assert h.fail_count == 0


def test_reset_health(quota):
    for _ in range(3):
        quota.record_failure("p3")
    assert quota.is_available("p3")[0] is False
    quota.reset_health("p3")
    assert quota.is_available("p3")[0] is True


def test_rate_limit_token_bucket(quota, monkeypatch):
    """滑动窗口 5/60：前 5 次放行，第 6 次被拒并给出等待秒数，窗口滑过后放行。"""
    from types import SimpleNamespace
    clock = [1000.0]
    monkeypatch.setattr("subangler.core.quota.time", SimpleNamespace(monotonic=lambda: clock[0]))
    limit = RateLimit(5, 60)
    for _ in range(5):
        assert quota.try_acquire("p4", limit)[0] is True
    allowed, wait = quota.try_acquire("p4", limit)
    assert allowed is False
    assert 55 <= wait <= 60
    clock[0] += 60.1
    assert quota.try_acquire("p4", limit)[0] is True
    # count=0 不限速
    assert quota.try_acquire("p5", RateLimit(0, 60))[0] is True


def test_quota_accounting(quota):
    quota.record_usage("p6", "download", remaining=18)
    quota.record_usage("p6", "download", remaining=17)
    status = quota.quota_status("p6")
    assert status["download"]["count"] == 2
    assert status["download"]["remaining"] == 17


def test_all_health(quota):
    quota.record_failure("p7")
    items = quota.all_health()
    assert any(i["provider"] == "p7" for i in items)


def test_all_health_wait_until_has_utc_marker(quota):
    """all_health 的 wait_until 是 naive UTC，输出必须带 Z，前端才不会多算时区偏移。"""
    quota.enter_wait("p7", 60)
    item = next(i for i in quota.all_health() if i["provider"] == "p7")
    assert item["wait_until"].endswith("Z")
    # 去掉标记后仍是可解析的 UTC 时间
    assert item["wait_until"][:-1] == quota.health("p7").wait_until.isoformat()


def test_all_health_cooldown_until_has_utc_marker(quota):
    """熔断冷却时间同样带 Z（基线已有偏移问题，一并修正）。"""
    for _ in range(3):
        quota.record_failure("p7")
    item = next(i for i in quota.all_health() if i["provider"] == "p7")
    assert item["cooldown_until"].endswith("Z")


def test_sliding_window_long_window(quota, monkeypatch):
    """长窗口 {count:3, window_seconds:3600}：第 4 次被拒，建议等待约 1 小时。"""
    from types import SimpleNamespace
    clock = [2000.0]
    monkeypatch.setattr("subangler.core.quota.time", SimpleNamespace(monotonic=lambda: clock[0]))
    limit = RateLimit(3, 3600)
    assert all(quota.try_acquire("long", limit)[0] for _ in range(3))
    allowed, wait = quota.try_acquire("long", limit)
    assert allowed is False
    assert 3500 <= wait <= 3600


def test_rate_limit_count_zero_is_unlimited(quota, monkeypatch):
    """count=0 不受窗口约束，任意次都放行。"""
    from types import SimpleNamespace
    monkeypatch.setattr("subangler.core.quota.time", SimpleNamespace(monotonic=lambda: 100.0))
    limit = RateLimit(0, 60)
    assert all(quota.try_acquire("free", limit)[0] for _ in range(50))
    assert quota.try_acquire("free", limit) == (True, 0.0)


def test_enter_wait_does_not_count_failure(quota):
    """配额事件只进 WAITING，连续 5 次也不会触发熔断。"""
    for _ in range(5):
        quota.enter_wait("qsrc", 30)
    h = quota.health("qsrc")
    assert h.state == "WAITING"
    assert h.fail_count == 0
    assert h.cooldown_until is None
    assert h.wait_until is not None


def test_enter_wait_keeps_farthest_deadline(quota):
    """重复进入等待不缩短已设置的恢复时间。"""
    quota.enter_wait("qsrc", 120)
    first = quota.health("qsrc").wait_until
    quota.enter_wait("qsrc", 10)
    assert quota.health("qsrc").wait_until == first


def test_waiting_lazy_recovery(quota):
    """wait_until 到点后 is_available() 自动恢复为 OK。"""
    quota.enter_wait("qsrc", 30)
    assert quota.is_available("qsrc")[0] is False
    with quota.SessionLocal() as session:
        row = session.get(type(quota.health("qsrc")), "qsrc")
        row.wait_until = utcnow_naive() - timedelta(seconds=1)
        session.commit()
    ok, reason = quota.is_available("qsrc")
    assert ok is True
    assert "配额等待结束" in reason
    h = quota.health("qsrc")
    assert h.state == "OK" and h.wait_until is None


def test_reset_health_clears_wait(quota):
    """手动解除等待：清 wait_until，状态回 OK。"""
    quota.enter_wait("qsrc", 600)
    assert quota.wait_remaining("qsrc") > 0
    quota.reset_health("qsrc")
    h = quota.health("qsrc")
    assert h.state == "OK"
    assert h.wait_until is None
    assert quota.wait_remaining("qsrc") == 0


def test_throttled_cooldown_switches_to_waiting(quota):
    """熔断冷却结束但配额等待未到 → 转 WAITING，不放行。"""
    for _ in range(3):
        quota.record_failure("qsrc", "boom")
    quota.enter_wait("qsrc", 600)
    assert quota.health("qsrc").state == "THROTTLED"
    with quota.SessionLocal() as session:
        row = session.get(type(quota.health("qsrc")), "qsrc")
        row.cooldown_until = utcnow_naive() - timedelta(seconds=1)
        session.commit()
    ok, reason = quota.is_available("qsrc")
    assert ok is False
    assert "配额等待" in reason
    assert quota.health("qsrc").state == "WAITING"


def test_throttled_cooldown_without_wait_recovers(quota):
    """熔断冷却结束且没有配额等待 → 直接恢复 OK。"""
    for _ in range(3):
        quota.record_failure("qsrc", "boom")
    with quota.SessionLocal() as session:
        row = session.get(type(quota.health("qsrc")), "qsrc")
        row.cooldown_until = utcnow_naive() - timedelta(seconds=1)
        session.commit()
    assert quota.is_available("qsrc") == (True, "冷却结束，已恢复")
    assert quota.health("qsrc").state == "OK"


def test_upstream_hits_reset_on_success(quota):
    """上游连续命中计数递增，成功一次清零。"""
    assert [quota.note_upstream_hit("qsrc") for _ in range(3)] == [1, 2, 3]
    quota.record_success("qsrc")
    assert quota.note_upstream_hit("qsrc") == 1


def test_waiting_only_returns_waiting_sources(quota):
    """waiting() 只返回处于 WAITING 且等待未结束的源。"""
    quota.enter_wait("waiter", 120)
    for _ in range(3):
        quota.record_failure("broken", "boom")
    result = quota.waiting(["waiter", "broken", "healthy"])
    assert list(result) == ["waiter"]
    assert 100 < result["waiter"] <= 120
