"""
按时间点手动截取视频帧并上传 MinIO 的路由模块。

改进要点：
1. 修复传入远程 URL 时未初始化 video_object_key 导致异常分支抛出 UnboundLocalError 的 Bug；
2. 补齐外链 URL 安全校验，阻断 file:// 与 SSRF；
3. 当 capture_frame 返回 None 时同样触发 MinIO 本地下载回退重试；
4. 使用统一 config_service（不强制要求配置 LLM Key），且同步 MinIO/DB 操作均下沉至线程池。
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import uuid

from fastapi import APIRouter, HTTPException, Request as FastAPIRequest

from fast_video_summary import FastVideoAnalyzer

from .config_service import build_config_model
from .media_utils import file_md5
from .minio_store import (
    extract_job_id_from_object_key,
    minio_download_to_file,
    minio_enabled,
    minio_object_etag_md5,
    minio_object_exists,
    minio_object_key,
    minio_presigned_url,
    minio_upload_file,
    normalize_video_object_key,
)
from .models import CaptureRequest
from .security import validate_outbound_url

router = APIRouter()
logger = logging.getLogger(__name__)


def _capture_with_fallback(
    *,
    video_source: str,
    video_object_key: str,
    video_md5: str,
    output_dir: str,
    config_dict: dict,
    timestamp: float,
) -> tuple[str, str]:
    """
    执行单帧截取：
    - 优先直接从 video_source（预签名 URL 或受校验外链）截帧；
    - 仅当来源为 MinIO 对象且直读返回空/异常时，临时下载到本地文件重试。
    返回 (相对图片路径, 最终 video_md5)。
    """
    image_path: str | None = None
    try:
        analyzer = FastVideoAnalyzer(video_path=video_source, output_dir=output_dir, config=config_dict)
        image_path = analyzer.capture_frame(timestamp=timestamp)
    except Exception as exc:
        logger.warning("直连截帧失败，尝试回退: %s", exc)
        image_path = None

    if image_path:
        return image_path, video_md5

    if not video_object_key:
        raise RuntimeError("Failed to capture frame from video source")

    with tempfile.NamedTemporaryFile(prefix="leader-video-", suffix=".mp4", delete=False) as tf:
        local_fallback_path = tf.name
    try:
        minio_download_to_file(video_object_key, local_fallback_path)
        resolved_md5 = video_md5 or file_md5(local_fallback_path)
        analyzer = FastVideoAnalyzer(video_path=local_fallback_path, output_dir=output_dir, config=config_dict)
        retry_path = analyzer.capture_frame(timestamp=timestamp)
        if not retry_path:
            raise RuntimeError("Failed to capture frame after local fallback")
        return retry_path, resolved_md5
    finally:
        try:
            os.remove(local_fallback_path)
        except OSError:
            pass


@router.post("/capture_frame")
async def capture_frame(req: FastAPIRequest, request: CaptureRequest):
    """
    从视频指定时间点截取一帧，上传至 MinIO 并可选记录至 MySQL 事件表。
    """
    logger.info("截取视频帧: target=%s timestamp=%ss", request.video_filename, request.timestamp)
    rel_video_path = (request.video_filename or "").replace("\\", "/").lstrip("/")

    if not minio_enabled():
        raise HTTPException(status_code=400, detail="MinIO 未启用，无法保存截图")

    video_object_key = ""
    video_md5 = (request.video_md5 or "").strip().lower()

    if rel_video_path.startswith(("http://", "https://")):
        try:
            video_source = validate_outbound_url(rel_video_path, allow_minio_host=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        job_id = str(uuid.uuid4())
    else:
        try:
            video_object_key = normalize_video_object_key(rel_video_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        exists = await asyncio.to_thread(minio_object_exists, video_object_key)
        if not exists:
            raise HTTPException(status_code=404, detail="Video file not found")

        job_id = extract_job_id_from_object_key(video_object_key) or str(uuid.uuid4())
        video_source = await asyncio.to_thread(minio_presigned_url, video_object_key)
        if not video_md5:
            video_md5 = await asyncio.to_thread(minio_object_etag_md5, video_object_key)

    config = await asyncio.to_thread(build_config_model, None, require_llm_key=False)

    with tempfile.TemporaryDirectory(prefix="leader-cap-") as temp_out:
        output_dir = os.path.join(temp_out, job_id)
        try:
            image_path, video_md5 = await asyncio.to_thread(
                _capture_with_fallback,
                video_source=video_source,
                video_object_key=video_object_key,
                video_md5=video_md5,
                output_dir=output_dir,
                config_dict=config.model_dump(),
                timestamp=request.timestamp,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        p_normalized = image_path.replace(os.sep, "/")
        object_key = minio_object_key("outputs", job_id, p_normalized)
        url = await asyncio.to_thread(
            minio_upload_file,
            os.path.join(output_dir, image_path),
            object_key,
            "image/jpeg",
        )

        if video_md5 and len(video_md5) == 32:
            try:
                from .mysql_store import append_artifact_event_by_md5

                await asyncio.to_thread(
                    append_artifact_event_by_md5,
                    video_md5,
                    artifact_type="captured_frame",
                    content_json={
                        "timestamp": float(request.timestamp),
                        "object_key": object_key,
                        "url": url,
                    },
                )
            except Exception as exc:
                logger.warning("记录截图事件到 MySQL 失败: %s", exc)

        return {"url": url, "timestamp": request.timestamp, "object_key": object_key, "video_md5": video_md5}
