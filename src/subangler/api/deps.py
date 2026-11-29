"""FastAPI 依赖：复用进程级 TaskContext，避免每个请求重建 SQLite 引擎。"""

from __future__ import annotations

from fastapi import Request

from ..worker.tasks import TaskContext


def get_ctx(request: Request) -> TaskContext:
    """返回 lifespan 中创建的唯一 TaskContext。"""
    return request.app.state.ctx
