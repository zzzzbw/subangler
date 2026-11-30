"""配额记账、限速、配额等待与熔断。

设计见《配额等待重试方案》v0.5：本地记账 + 滑动窗口限速 + 配额等待（WAITING）
+ 连续失败熔断冷却（THROTTLED）。配额事件只进等待、不计熔断失败数。
所有状态落 SQLite（quota_ledger 表 + provider_health 表），重启不丢。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from ..config import RateLimit
from .db import make_engine, utcnow_naive as _now
from .models import Base, ProviderHealth, QuotaLedger as LedgerRow, ensure_schema


class QuotaManager:
    """线程安全的配额/限速/熔断管理器。"""

    def __init__(self, db_path: str, default_cooldown_minutes: int = 120, failure_threshold: int = 3):
        self.engine = make_engine(db_path)
        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)
        Base.metadata.create_all(self.engine)
        ensure_schema(self.engine)
        self.default_cooldown = default_cooldown_minutes
        self.failure_threshold = failure_threshold
        self._locks: dict[str, threading.Lock] = {}
        # 滑动窗口：每个源一个「最近窗口内请求时间戳」队列（monotonic 时钟）。
        self._windows: dict[str, deque[float]] = {}
        # 上游连续命中计数：用于持续限流时的等待翻倍，成功一次清零。
        self._upstream_hits: dict[str, int] = {}

    def _lock(self, provider: str) -> threading.Lock:
        return self._locks.setdefault(provider, threading.Lock())

    # ---- 熔断状态 ----
    def health(self, provider: str) -> ProviderHealth:
        with self.SessionLocal() as session:
            row = session.get(ProviderHealth, provider)
            if row is None:
                row = ProviderHealth(provider=provider, state="OK", fail_count=0)
                session.add(row)
                session.commit()
            if row.fail_count is None:
                row.fail_count = 0
            return row

    def is_available(self, provider: str) -> tuple[bool, str]:
        """惰性状态恢复：WAITING 到点 → OK；THROTTLED 冷却到点按 wait_until 分流。"""
        h = self.health(provider)
        if h.state == "OK":
            return True, ""

        # WAITING：等待到点自动恢复。
        if h.state == "WAITING":
            if h.wait_until and h.wait_until <= _now():
                self.reset_health(provider)
                return True, "配额等待结束，已恢复"
            remaining = int((h.wait_until - _now()).total_seconds()) if h.wait_until else 0
            return False, f"配额等待，约 {max(remaining, 0)}s 后恢复"

        # THROTTLED
        if h.cooldown_until and h.cooldown_until <= _now():
            # 冷却结束：若同时挂着未到的 wait_until，转入 WAITING 继续等配额；否则恢复。
            if h.wait_until and h.wait_until > _now():
                with self._lock(provider), self.SessionLocal() as session:
                    row = session.get(ProviderHealth, provider)
                    if row:
                        row.state = "WAITING"
                        row.cooldown_until = None
                        session.commit()
                remaining = int((h.wait_until - _now()).total_seconds())
                return False, f"配额等待，约 {max(remaining, 0)}s 后恢复"
            self.reset_health(provider)
            return True, "冷却结束，已恢复"
        remaining = int((h.cooldown_until - _now()).total_seconds()) if h.cooldown_until else 0
        return False, f"{h.state}，冷却剩余 {max(remaining, 0)}s"

    def record_success(self, provider: str) -> None:
        with self._lock(provider), self.SessionLocal() as session:
            row = session.get(ProviderHealth, provider)
            if row:
                row.fail_count = 0
                row.cooldown_until = None
                # 仍在配额等待中则保持 WAITING，不提前放行。
                if row.wait_until and row.wait_until > _now():
                    row.state = "WAITING"
                else:
                    row.state = "OK"
                    row.wait_until = None
                row.last_check = _now()
                session.commit()
        # 成功一次清零上游连续命中计数（翻倍只对持续限流生效）。
        with self._lock(provider):
            self._upstream_hits[provider] = 0

    def record_failure(self, provider: str, reason: str = "") -> bool:
        """返回是否刚刚触发熔断。仅真实故障调用；配额事件不得调用本方法。"""
        tripped = False
        with self._lock(provider), self.SessionLocal() as session:
            row = session.get(ProviderHealth, provider)
            if row is None:
                row = ProviderHealth(provider=provider, state="OK", fail_count=0)
                session.add(row)
            row.fail_count = (row.fail_count or 0) + 1
            row.last_check = _now()
            if row.fail_count >= self.failure_threshold:
                row.state = "THROTTLED"
                row.cooldown_until = _now() + timedelta(minutes=self.default_cooldown)
                tripped = True
            session.commit()
        return tripped

    def reset_health(self, provider: str) -> None:
        with self._lock(provider), self.SessionLocal() as session:
            row = session.get(ProviderHealth, provider)
            if row:
                row.fail_count = 0
                row.state = "OK"
                row.cooldown_until = None
                row.wait_until = None
                session.commit()

    # ---- 滑动窗口限速 ----
    def try_acquire(self, provider: str, limit: RateLimit) -> tuple[bool, float]:
        """返回 (是否放行, 被拒时建议等待秒数)。count <= 0 不限速。"""
        if limit.count <= 0:
            return True, 0.0
        now = time.monotonic()
        with self._lock(provider):
            window = deque(self._windows.get(provider, ()))
            cutoff = now - limit.window_seconds
            while window and window[0] <= cutoff:
                window.popleft()
            if len(window) < limit.count:
                window.append(now)
                self._windows[provider] = window
                return True, 0.0
            wait = limit.window_seconds - (now - window[0])
            self._windows[provider] = window
            return False, max(0.0, wait)

    def clear_window(self, provider: str) -> None:
        """清空该源滑动窗口（上游报限流时以站点为准）。"""
        with self._lock(provider):
            self._windows[provider] = deque()

    # ---- 配额等待 ----
    def enter_wait(self, provider: str, seconds: float) -> datetime:
        """把源置为 WAITING 并记录 wait_until=max(原值, now+seconds)；返回 wait_until。

        已是 THROTTLED 则保持 THROTTLED，只延长 wait_until。不增加 fail_count。
        """
        target = _now() + timedelta(seconds=max(0.0, seconds))
        with self._lock(provider), self.SessionLocal() as session:
            row = session.get(ProviderHealth, provider)
            if row is None:
                row = ProviderHealth(provider=provider, state="OK", fail_count=0)
                session.add(row)
            if row.state == "OK":
                row.state = "WAITING"
            # THROTTLED 保持不变，WAITING 保持 WAITING。
            if row.wait_until is None or row.wait_until < target:
                row.wait_until = target
            session.commit()
            result = row.wait_until
        return result

    def wait_remaining(self, provider: str) -> float:
        """wait_until 为空或已过返回 0，否则返回剩余秒数。"""
        h = self.health(provider)
        if not h.wait_until:
            return 0.0
        return max(0.0, (h.wait_until - _now()).total_seconds())

    def note_upstream_hit(self, provider: str) -> int:
        """上游信号 +1 并返回当前连续命中次数；成功一次由 record_success 清零。"""
        with self._lock(provider):
            count = self._upstream_hits.get(provider, 0) + 1
            self._upstream_hits[provider] = count
            return count

    def waiting(self, names: list[str]) -> dict[str, float]:
        """返回给定源中处于 WAITING 的 {name: 剩余秒数}。"""
        result: dict[str, float] = {}
        for name in names:
            h = self.health(name)
            if h.state == "WAITING" and h.wait_until and h.wait_until > _now():
                result[name] = max(0.0, (h.wait_until - _now()).total_seconds())
        return result

    # ---- 配额记账 ----
    def record_usage(self, provider: str, action: str = "download", remaining: int | None = None,
                     reset_at: datetime | None = None) -> None:
        day = _now().strftime("%Y-%m-%d")
        with self._lock(provider), self.SessionLocal() as session:

            row = session.execute(
                select(LedgerRow).where(
                    LedgerRow.provider == provider, LedgerRow.day == day, LedgerRow.action == action
                )
            ).scalar_one_or_none()
            if row is None:
                row = LedgerRow(provider=provider, day=day, action=action, count=0)
                session.add(row)
            row.count += 1
            if remaining is not None:
                row.remaining = remaining
            if reset_at is not None:
                row.reset_at = reset_at
            session.commit()

    def quota_status(self, provider: str) -> dict[str, Any]:
        day = _now().strftime("%Y-%m-%d")
        with self.SessionLocal() as session:

            rows = session.execute(
                select(LedgerRow).where(LedgerRow.provider == provider, LedgerRow.day == day)
            ).scalars().all()
        return {
            p.action: {"count": p.count, "remaining": p.remaining, "reset_at": p.reset_at.isoformat() if p.reset_at else None}
            for p in rows
        }

    def all_health(self) -> list[dict[str, Any]]:
        with self.SessionLocal() as session:
            rows = session.execute(select(ProviderHealth)).scalars().all()
        return [
            {
                "provider": r.provider,
                "state": r.state,
                "fail_count": r.fail_count,
                "cooldown_until": r.cooldown_until.isoformat() + "Z" if r.cooldown_until else None,
                "wait_until": r.wait_until.isoformat() + "Z" if r.wait_until else None,
                "last_check": r.last_check.isoformat() if r.last_check else None,
            }
            for r in rows
        ]
