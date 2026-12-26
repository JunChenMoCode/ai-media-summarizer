"""
MinIO 直传预签名路由模块。
"""

from __future__ import annotations

import asyncio
import re
import uuid

from fastapi import APIRouter, HTTPException, Request as FastAPIRequest

from .minio_store import (
    minio_enabled,
    minio_object_key,
    minio_presigned_put_url,
    minio_presigned_url,
)
from .models import PresignUploadRequest
from .security import has_path_traversal

router = APIRouter()


def _sanitize_filename(name: str) -> str:
    """
    清洗上传文件名：移除路径分隔符、路径穿越片段与危险控制字符。
    """
    n = (name or "").strip().replace("\\", "/")
    n = n.split("/")[-1].strip()
    n = re.sub(r"[\x00-\x1f\x7f]+", "", n)
    if not n or n in (".", "..") or has_path_traversal(n):
        return "video.mp4"
    return n[:180]


@router.post("/minio/presign_upload")
async def minio_presign_upload(req: FastAPIRequest, request: PresignUploadRequest):
    """
    给前端生成一个“直传 MinIO”用的预签名 PUT URL。
    """
    if not minio_enabled():
        raise HTTPException(status_code=400, detail="MinIO 未启用")

    filename = _sanitize_filename(request.filename or "")
    job_id = str(uuid.uuid4())
    object_key = minio_object_key("uploads", job_id, filename)

    # 将潜在的桶探测放到线程池执行，避免阻塞事件循环
    upload_url = await asyncio.to_thread(minio_presigned_put_url, object_key, 1)
    video_url = await asyncio.to_thread(minio_presigned_url, object_key)

    return {
        "job_id": job_id,
        "filename": filename,
        "object_key": object_key,
        "upload_url": upload_url,
        "video_url": video_url,
    }
