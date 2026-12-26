"""
异步后台任务状态存储与队列管理模块。

改进要点：
1. 移除模块导入期的 MySQL 查询与 asyncio.Queue 创建，统一在 FastAPI lifespan 中显式初始化；
2. 维护事件循环引用，支持同步/线程池路由安全入队（call_soon_threadsafe）；
3. 限制单个任务内存日志条数上限，避免长时间运行内存无限膨胀；
4. 跟踪运行中的 asyncio.Task，使 cancel_task 能真正中断执行；
5. 删除任务时兼容超出内存缓存条数的历史 DB 任务，避免旧任务无法删除。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MAX_TASK_LOG_LINES = 200

try:
    from .mysql_store import (
        db_add_task,
        db_delete_task,
        db_get_all_tasks,
        db_get_task,
        db_update_task,
        mysql_enabled,
    )

    HAS_MYSQL = True
except ImportError:
    HAS_MYSQL = False


class TaskStatus(str, Enum):
    """后台任务生命周期状态枚举。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Task(BaseModel):
    """后台分析任务数据模型。"""

    id: str
    url: str
    type: str = "video"
    status: TaskStatus = TaskStatus.PENDING
    progress: int = 0
    logs: List[str] = Field(default_factory=list)
    created_at: float
    result: Optional[Dict] = None
    error: Optional[str] = None
    config: Optional[Dict] = None

    def append_log(self, message: str) -> None:
        """
        线程安全地追加单条任务日志，并裁剪至最大保留条数。
        """
        with _STATE_LOCK:
            self.logs.append(str(message))
            if len(self.logs) > MAX_TASK_LOG_LINES:
                self.logs = self.logs[-MAX_TASK_LOG_LINES:]

    def update_progress(self, progress: int, message: str | None = None) -> None:
        """
        线程安全地更新任务进度与可选日志。
        """
        clamped = max(0, min(100, int(progress)))
        with _STATE_LOCK:
            self.progress = clamped
            if message:
                self.logs.append(str(message))
                if len(self.logs) > MAX_TASK_LOG_LINES:
                    self.logs = self.logs[-MAX_TASK_LOG_LINES:]

    def save(self) -> None:
        """将当前任务快照持久化到 MySQL（如已启用）。"""
        if not (HAS_MYSQL and mysql_enabled()):
            return
        with _STATE_LOCK:
            status_val = self.status.value if isinstance(self.status, TaskStatus) else str(self.status)
            progress_val = self.progress
            result_val = self.result
            error_val = self.error
            logs_snapshot = list(self.logs[-MAX_TASK_LOG_LINES:])
        db_update_task(
            self.id,
            status=status_val,
            progress=progress_val,
            result=result_val,
            error=error_val,
            logs=logs_snapshot,
        )


_STATE_LOCK = threading.RLock()
tasks: Dict[str, Task] = {}
_running_handles: Dict[str, asyncio.Task] = {}
queue: Optional[asyncio.Queue[str]] = None
_event_loop: Optional[asyncio.AbstractEventLoop] = None


def get_task_queue() -> asyncio.Queue[str]:
    """
    获取当前绑定在事件循环上的任务队列；若尚未初始化则按需创建。
    """
    global queue
    if queue is None:
        queue = asyncio.Queue()
    return queue


def _enqueue_id_threadsafe(task_id: str) -> None:
    """
    将任务 ID 安全投递至异步队列（兼容主事件循环线程与工作线程池）。
    """
    q = get_task_queue()
    if _event_loop is not None and _event_loop.is_running():
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is _event_loop:
            q.put_nowait(task_id)
        else:
            _event_loop.call_soon_threadsafe(q.put_nowait, task_id)
    else:
        q.put_nowait(task_id)


def init_task_store(loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
    """
    在 FastAPI lifespan 启动阶段初始化任务队列，并从 MySQL 恢复历史与待处理任务。
    """
    global queue, _event_loop
    _event_loop = loop or asyncio.get_running_loop()
    queue = asyncio.Queue()
    _load_tasks_from_db()


def _load_tasks_from_db() -> None:
    """从数据库加载最近任务；将 pending 任务重新入队，将上次中断的 running 任务标记为失败。"""
    if not HAS_MYSQL or not mysql_enabled():
        return

    try:
        db_tasks = db_get_all_tasks(limit=200, offset=0)
    except Exception as exc:
        logger.warning("启动恢复任务列表失败（将从空队列启动）: %s", exc)
        return

    for dt in db_tasks:
        try:
            task = Task(
                id=dt["id"],
                url=dt["url"],
                type=dt["type"],
                status=TaskStatus(dt["status"]),
                progress=dt["progress"],
                created_at=dt["created_at"],
                result=dt["result"],
                error=dt["error"],
                config=dt["config"],
                logs=(dt["logs"] or [])[-MAX_TASK_LOG_LINES:],
            )
            with _STATE_LOCK:
                tasks[task.id] = task
            if task.status == TaskStatus.PENDING:
                _enqueue_id_threadsafe(task.id)
            elif task.status == TaskStatus.RUNNING:
                task.status = TaskStatus.FAILED
                task.error = "Interrupted by server restart"
                task.save()
        except Exception as exc:
            logger.warning("恢复任务 %s 失败: %s", dt.get("id"), exc)


def register_running_handle(task_id: str, handle: asyncio.Task) -> None:
    """记录正在执行的异步任务句柄，便于用户取消时主动中止。"""
    with _STATE_LOCK:
        _running_handles[task_id] = handle


def clear_running_handle(task_id: str) -> None:
    """清理已结束任务的异步句柄引用。"""
    with _STATE_LOCK:
        _running_handles.pop(task_id, None)


def get_all_tasks() -> List[Task]:
    """按创建时间倒序返回内存中的所有任务。"""
    with _STATE_LOCK:
        return sorted(tasks.values(), key=lambda x: x.created_at, reverse=True)


def get_task(task_id: str) -> Optional[Task]:
    """按 ID 查询内存中的任务对象。"""
    with _STATE_LOCK:
        return tasks.get(task_id)


def add_task(url: str, task_type: str = "video", config: Optional[Dict] = None, created_at: float = 0.0) -> Task:
    """创建新任务、持久化至数据库并安全投递至执行队列。"""
    task_id = str(uuid.uuid4())
    task = Task(
        id=task_id,
        url=url,
        type=task_type,
        created_at=created_at if created_at and created_at > 0 else time.time(),
        status=TaskStatus.PENDING,
        config=config,
    )
    with _STATE_LOCK:
        tasks[task_id] = task

    if HAS_MYSQL and mysql_enabled():
        db_add_task(task_id, url, task_type, task.created_at, config)

    _enqueue_id_threadsafe(task_id)
    return task


def cancel_task(task_id: str) -> bool:
    """取消等待中或执行中的任务，并通知正在运行的协程中止。"""
    handle: Optional[asyncio.Task] = None
    with _STATE_LOCK:
        task = tasks.get(task_id)
        if not task:
            return False
        if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
            task.status = TaskStatus.CANCELLED
            task.logs.append("Task cancelled by user.")
            handle = _running_handles.get(task_id)
    task.save()
    if handle is not None and not handle.done():
        if _event_loop is not None and _event_loop.is_running():
            _event_loop.call_soon_threadsafe(handle.cancel)
        else:
            handle.cancel()
    return True


def delete_task(task_id: str) -> bool:
    """删除任务（同时清理内存缓存与 MySQL 持久化记录，兼容历史分页任务）。"""
    removed_mem = False
    with _STATE_LOCK:
        if task_id in tasks:
            del tasks[task_id]
            removed_mem = True
        _running_handles.pop(task_id, None)

    removed_db = False
    if HAS_MYSQL and mysql_enabled():
        removed_db = bool(db_delete_task(task_id))
    return removed_mem or removed_db
