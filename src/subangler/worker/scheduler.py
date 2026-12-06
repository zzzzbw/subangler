"""定时扫描：按 media_library.scan_cron 触发 scan_library 任务。

支持每天 / 每周 / 每小时 / 每 n 分钟（按标准 cron 语义解析第 5 字段）。
用线程定时检查，避免引入 APScheduler 依赖。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Callable

from sqlalchemy import select

from ..core.models import MediaLibrary
from .tasks import TaskContext, enqueue_scan

logger = logging.getLogger(__name__)

# cron 第 5 字段：MON=0 … SUN=6（与 datetime.weekday() 一致）
_WEEKDAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def parse_scan_cron(cron: str) -> tuple[str, int, int, int | None] | None:
    """解析 scan_cron，返回 (种类, 主参数, 次参数, 星期几)。

    - "m h * * *" → ("daily", h, m, None)
    - "m h * * MON" / "0-6" → ("weekly", h, m, weekday)
    - "m * * * *" → ("hourly", m, 0, None)
    - "*/n * * * *" → ("every_n_minutes", n, 0, None)，n ≥ 5
    - 其余（含第 3、4 字段不是 * 的组合）→ None
    """
    parts = cron.split()
    if len(parts) != 5:
        return None
    minute_s, hour_s, dom, mon, dow = parts
    if dom != "*" or mon != "*":
        return None

    # 每 n 分钟："*/n * * * *"
    if minute_s.startswith("*/"):
        if hour_s != "*":
            return None
        try:
            n = int(minute_s[2:])
        except ValueError:
            return None
        return ("every_n_minutes", n, 0, None) if n >= 5 else None

    # 每小时："m * * * *"
    if hour_s == "*":
        if not minute_s.isdigit():
            return None
        m = int(minute_s)
        return ("hourly", m, 0, None) if 0 <= m <= 59 else None

    # 每天 / 每周："m h * * *" / "m h * * DOW"
    if not (minute_s.isdigit() and hour_s.isdigit()):
        return None
    m, h = int(minute_s), int(hour_s)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    if dow == "*":
        return ("daily", h, m, None)
    weekday = _WEEKDAYS.get(dow.upper())
    if weekday is None and dow.isdigit() and 0 <= int(dow) <= 6:
        weekday = int(dow)
    if weekday is not None:
        return ("weekly", h, m, weekday)
    return None


class ScanScheduler:
    def __init__(self, ctx: TaskContext, check_interval_seconds: int = 60,
                 now_fn: Callable[[], datetime] | None = None):
        self.ctx = ctx
        self.check_interval = check_interval_seconds
        # 可注入当前时间，便于测试"到点触发"而不依赖真实时钟。
        self._now = now_fn or datetime.now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_run: dict[int, str] = {}
        self._last_enqueue: dict[int, datetime] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="subangler-scheduler")
        self._thread.start()
        logger.info("scheduler started")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    @staticmethod
    def _cron_hhmm(cron: str) -> tuple[int, int] | None:
        """兼容旧调用：只接受 daily，返回 (h, m)。"""
        parsed = parse_scan_cron(cron)
        if parsed and parsed[0] == "daily":
            return parsed[1], parsed[2]
        return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._check()
            except Exception as exc:  # noqa: BLE001
                logger.exception("scheduler check error: %s", exc)
            self._stop.wait(self.check_interval)

    def _check(self) -> None:
        now = self._now()
        today = now.strftime("%Y-%m-%d")
        with self.ctx.SessionLocal() as session:
            libs = session.execute(select(MediaLibrary).where(MediaLibrary.enabled.is_(True))).scalars().all()
            for lib in libs:
                schedule = parse_scan_cron(lib.scan_cron)
                if schedule is None:
                    logger.warning("unsupported cron for library %s: %s", lib.id, lib.scan_cron)
                    continue
                kind, first, second, weekday = schedule

                if kind == "every_n_minutes":
                    # 第一次被看到时只记时间，不立即触发（避免启动即扫描）。
                    last = self._last_enqueue.get(lib.id)
                    if last is None:
                        self._last_enqueue[lib.id] = now
                        continue
                    if (now - last).total_seconds() < first * 60:
                        continue
                    should_run = True
                    key = f"{lib.id}:{today}:{now.hour}:{now.minute}"
                elif kind == "hourly":
                    should_run = now.minute == first
                    key = f"{lib.id}:{today}:{now.hour}"
                elif kind == "weekly":
                    should_run = (now.weekday() == weekday
                                  and now.hour == first and now.minute == second)
                    key = f"{lib.id}:{today}:{first}:{second}"
                else:  # daily
                    should_run = now.hour == first and now.minute == second
                    key = f"{lib.id}:{today}:{first}:{second}"

                if not should_run:
                    continue
                if self._last_run.get(lib.id) == key:
                    continue
                self._last_run[lib.id] = key
                if kind == "every_n_minutes":
                    self._last_enqueue[lib.id] = now
                job, created = enqueue_scan(session, lib.id, "incremental")
                if created:
                    logger.info("scheduled scan for library %s", lib.id)
