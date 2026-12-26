"""
异步任务管理与配置持久化路由模块。

改进要点：
1. 移除打印原始请求体与明文 API Key 的调试日志；
2. 修复 retry_task 中 str(TaskStatus.FAILED) != "failed" 导致重试恒失败的 Bug；
3. 统一校验分页参数边界与返回体结构，且屏蔽 MySQL 返回任务中的 config 密钥字段；
4. 所有同步 MySQL / 任务持久化调用移至线程池执行，不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from .config_service import sanitize_config
from .mysql_store import (
    db_count_tasks,
    db_get_all_tasks,
    db_get_task,
    load_app_config,
    mysql_enabled,
    save_app_config,
)
from .task_store import Task, TaskStatus, add_task, cancel_task, delete_task, get_all_tasks, get_task

router = APIRouter()
logger = logging.getLogger(__name__)

# 控制单次 JSON 配置/入队请求体上限，防止恶意超大包消耗内存
MAX_JSON_BODY_BYTES = 1 * 1024 * 1024


class EnqueueRequest(BaseModel):
    """入队请求模型。"""

    url: str
    type: str = "video"
    config: Optional[Dict[str, Any]] = None


async def _read_json_body(request: Request) -> dict[str, Any]:
    """
    安全读取并解析受字节上限保护的 JSON 请求体。
    """
    body_bytes = await request.body()
    if len(body_bytes) > MAX_JSON_BODY_BYTES:
        raise HTTPException(status_code=413, detail="请求体过大")
    if not body_bytes:
        return {}
    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无效的 JSON 请求体: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return parsed


def _strip_task_secrets(item: dict[str, Any]) -> dict[str, Any]:
    """
    列表输出前移除任务中的 config 字段，防止泄露明文 API Key。
    """
    cleaned = dict(item)
    cleaned.pop("config", None)
    return cleaned


@router.post("/enqueue")
async def enqueue_task(request: Request):
    """创建并投递后台音视频或文档分析任务。"""
    data = await _read_json_body(request)
    req_url = str(data.get("url") or "").strip()
    if not req_url:
        raise HTTPException(status_code=400, detail="缺少必填字段 url")

    req_type = str(data.get("type") or "video").strip().lower()
    if req_type not in ("video", "audio", "file", "document"):
        raise HTTPException(status_code=400, detail=f"不支持的任务类型: {req_type}")

    req_config = data.get("config")
    if req_config is not None and not isinstance(req_config, dict):
        raise HTTPException(status_code=400, detail="config 字段必须是对象")

    logger.info("任务入队: type=%s config=%s", req_type, sanitize_config(req_config))
    task = await asyncio.to_thread(add_task, req_url, req_type, req_config)
    return {"status": "queued", "task_id": task.id}


@router.post("/config")
async def save_latest_config(request: Request):
    """持久化前端设置页下发的全局配置到 MySQL。"""
    data = await _read_json_body(request)
    raw_cfg = data.get("config", data)
    if isinstance(raw_cfg, str):
        try:
            raw_cfg = json.loads(raw_cfg)
        except Exception:
            raw_cfg = {}
    if not isinstance(raw_cfg, dict):
        raw_cfg = {}

    if not mysql_enabled():
        return {"status": "ok", "persisted": False}

    try:
        await asyncio.to_thread(save_app_config, raw_cfg)
        return {"status": "ok", "persisted": True}
    except Exception as exc:
        logger.error("保存配置失败: %s", exc)
        raise HTTPException(status_code=500, detail="保存配置失败") from exc


@router.get("/config")
async def get_latest_config():
    """读取已保存的全局配置（MySQL 未启用时返回空对象而非 500）。"""
    if not mysql_enabled():
        return {}
    try:
        return await asyncio.to_thread(load_app_config)
    except Exception as exc:
        logger.error("读取配置失败: %s", exc)
        raise HTTPException(status_code=500, detail="读取配置失败") from exc


@router.get("")
async def list_tasks(
    page: int = Query(1, ge=1, le=10000),
    size: int = Query(10, ge=1, le=100),
):
    """分页查询后台任务列表，统一返回 {total, page, size, items} 结构。"""
    try:
        if mysql_enabled():
            offset = (page - 1) * size
            tasks_data, total = await asyncio.gather(
                asyncio.to_thread(db_get_all_tasks, size, offset),
                asyncio.to_thread(db_count_tasks),
            )
            return {
                "total": total,
                "page": page,
                "size": size,
                "items": [_strip_task_secrets(item) for item in tasks_data],
            }
    except Exception as exc:
        logger.warning("从 MySQL 查询任务列表失败，回退至内存态: %s", exc)

    items = get_all_tasks()
    total = len(items)
    start = (page - 1) * size
    end = start + size
    paged_items = [t.model_dump(exclude={"config"}) for t in items[start:end]]
    return {
        "total": total,
        "page": page,
        "size": size,
        "items": paged_items,
    }


@router.delete("/{task_id}")
async def remove_task(task_id: str):
    """取消并删除指定后台任务。"""
    await asyncio.to_thread(cancel_task, task_id)
    deleted = await asyncio.to_thread(delete_task, task_id)
    if deleted:
        return {"status": "deleted"}
    raise HTTPException(status_code=404, detail="Task not found")


@router.post("/{task_id}/retry")
async def retry_task(task_id: str):
    """重新入队执行已失败的任务。"""
    task = get_task(task_id)
    if not task and mysql_enabled():
        task_data = await asyncio.to_thread(db_get_task, task_id)
        if task_data:
            task = Task(**task_data)

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # 使用枚举值比对（修复 Python 3.10+ str(TaskStatus.FAILED) == "TaskStatus.FAILED" 的 Bug）
    status_val = task.status.value if isinstance(task.status, TaskStatus) else str(task.status)
    if status_val != TaskStatus.FAILED.value:
        raise HTTPException(status_code=400, detail="Only failed tasks can be retried")

    new_task = await asyncio.to_thread(
        add_task,
        task.url,
        task.type,
        task.config,
        task.created_at,
    )
    return {"status": "queued", "task_id": new_task.id}
