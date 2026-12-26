"""
视频流式分析、分析详情查询、列表分页、标签聚合与级联删除路由模块。

改进要点：
1. 移除打印明文 API Key 的调试日志，改用脱敏配置记录；
2. 跨线程进度队列改用 loop.call_soon_threadsafe，修复 asyncio.Queue 线程安全缺陷；
3. 临时下载的原视频存放于 output_dir 之外，避免被 minio_upload_tree 重复上传至 outputs/；
4. 全部保存 artifact_meta 并在读取/删除时兼容 meta 与 meta_json，彻底修复删除资产时 MinIO 孤儿泄漏；
5. 全部同步 MySQL 与 MinIO 调用下沉至 asyncio.to_thread，不再冻结事件循环。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import uuid
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, HTTPException, Query, Request as FastAPIRequest
from fastapi.responses import StreamingResponse

from fast_video_summary import FastVideoAnalyzer

from .config_service import load_effective_config_dict, sanitize_config
from .media_utils import file_md5
from .minio_store import (
    extract_job_id_from_object_key,
    minio_download_to_file,
    minio_enabled,
    minio_object_etag_md5,
    minio_object_exists,
    minio_object_key,
    minio_presigned_url,
    minio_remove_folder,
    minio_remove_object,
    minio_upload_tree,
    normalize_video_object_key,
)
from .models import AnalyzePathRequest
from .security import DEFAULT_MAX_MEDIA_BYTES, safe_download_to_file

router = APIRouter()
logger = logging.getLogger(__name__)


def _parse_subtitle_lines(raw_transcript: str) -> list[dict]:
    """将 `[12.34s] 文本` 格式的原始转录文本解析为结构化字幕列表。"""
    subtitle_lines: list[dict] = []
    for ln in str(raw_transcript or "").splitlines():
        match = re.match(r"^\[(\d+(?:\.\d+)?)s\]\s*(.*)$", ln.strip())
        if not match:
            continue
        subtitle_lines.append({"timestamp": float(match.group(1)), "text": match.group(2)})
    return subtitle_lines


def _persist_video_analysis(
    *,
    video_md5: str,
    ai_analysis: dict,
    report_content: str,
    source_kind: str,
    source_ref: str,
    meta: dict,
) -> None:
    """将视频分析全部产物持久化到 MySQL，并统一携带脱敏后的 artifact_meta。"""
    from .mysql_store import save_artifact_by_md5

    media_type = str(ai_analysis.get("media_type", "") or "")
    display_name = str(ai_analysis.get("title") or "").strip() or None

    save_artifact_by_md5(
        video_md5,
        media_type=media_type,
        asset_type=media_type,
        display_name=display_name,
        source_kind=source_kind,
        source_ref=source_ref or None,
        meta=meta,
        artifact_type="ai_analysis",
        artifact_version=1,
        content_json=ai_analysis,
        artifact_meta=meta,
    )
    save_artifact_by_md5(
        video_md5,
        media_type=media_type,
        asset_type=media_type,
        source_kind=source_kind,
        source_ref=source_ref or None,
        meta=meta,
        artifact_type="report_markdown",
        artifact_version=1,
        content_text=report_content,
        artifact_meta=meta,
    )

    raw_transcript = ai_analysis.get("raw_transcript")
    if raw_transcript:
        save_artifact_by_md5(
            video_md5,
            media_type=media_type,
            asset_type=media_type,
            source_kind=source_kind,
            source_ref=source_ref or None,
            meta=meta,
            artifact_type="raw_transcript",
            artifact_version=1,
            content_text=str(raw_transcript),
            artifact_meta=meta,
        )
        subtitle_lines = _parse_subtitle_lines(str(raw_transcript))
        if subtitle_lines:
            save_artifact_by_md5(
                video_md5,
                media_type=media_type,
                asset_type=media_type,
                source_kind=source_kind,
                source_ref=source_ref or None,
                meta=meta,
                artifact_type="subtitle_lines",
                artifact_version=1,
                content_json={"lines": subtitle_lines},
                artifact_meta=meta,
            )

    captured_frames = [
        {
            "url": seg["image_url"],
            "timestamp": seg.get("timestamp", 0),
            "object_key": seg.get("image_object_key", ""),
        }
        for seg in ai_analysis.get("segments", [])
        if isinstance(seg, dict) and seg.get("image_url")
    ]
    if captured_frames:
        save_artifact_by_md5(
            video_md5,
            media_type=media_type,
            asset_type=media_type,
            source_kind=source_kind,
            source_ref=source_ref or None,
            meta=meta,
            artifact_type="captured_frames",
            artifact_version=1,
            content_json=captured_frames,
            artifact_meta=meta,
        )


@router.post("/analyze_path")
async def analyze_video_by_path(req: FastAPIRequest, request: AnalyzePathRequest):
    """
    启动一次视频分析并以逐行 JSON 流式推送进度。
    """

    async def event_generator():
        try:
            config = await asyncio.to_thread(load_effective_config_dict, request.config, require_llm_key=True)
            logger.info("启动视频分析: config=%s", sanitize_config(config))

            yield json.dumps({"status": "progress", "message": "视频加载成功，开始分析..."}) + "\n"

            loop = asyncio.get_running_loop()
            video_object_key = ""
            job_id = ""
            video_source = ""
            video_url = ""
            video_md5 = ""
            source_kind = ""
            source_ref = ""

            video_ref = (request.video_path or "").strip()
            parsed = urlparse(video_ref)

            if parsed.scheme in ("http", "https"):
                job_id = str(uuid.uuid4())
                video_url = video_ref
                source_kind = "url"
                source_ref = video_ref
            else:
                if not minio_enabled():
                    raise RuntimeError("MinIO 未启用，无法分析视频")

                rel_url_path = video_ref.replace("\\", "/").lstrip("/")
                video_object_key = normalize_video_object_key(rel_url_path)
                exists = await asyncio.to_thread(minio_object_exists, video_object_key)
                if not exists:
                    raise RuntimeError("视频文件不存在")

                job_id = extract_job_id_from_object_key(video_object_key) or str(uuid.uuid4())
                video_url = await asyncio.to_thread(minio_presigned_url, video_object_key)
                source_kind = "minio"
                source_ref = video_object_key

            # 分析产物写入 temp_out/outputs，临时下载源视频放在 temp_out/source，避免被误传到 MinIO outputs/
            with tempfile.TemporaryDirectory(prefix="leader-out-") as temp_out:
                output_dir = os.path.join(temp_out, job_id)
                os.makedirs(output_dir, exist_ok=True)

                if parsed.scheme in ("http", "https"):
                    yield json.dumps({"status": "progress", "message": "正在安全下载视频以计算 md5..."}) + "\n"
                    url_ext = os.path.splitext(parsed.path or "")[1] or ".mp4"
                    local_source = os.path.join(temp_out, f"source{url_ext}")
                    await asyncio.to_thread(
                        safe_download_to_file,
                        video_ref,
                        local_source,
                        max_bytes=DEFAULT_MAX_MEDIA_BYTES,
                        timeout=120.0,
                        allow_minio_host=True,
                    )
                    video_md5 = await asyncio.to_thread(file_md5, local_source)
                    video_source = local_source
                else:
                    etag_md5 = await asyncio.to_thread(minio_object_etag_md5, video_object_key)
                    if etag_md5:
                        video_md5 = etag_md5
                        video_source = await asyncio.to_thread(minio_presigned_url, video_object_key)
                    else:
                        yield json.dumps({"status": "progress", "message": "正在下载视频以计算 md5..."}) + "\n"
                        local_source = os.path.join(temp_out, "source.mp4")
                        await asyncio.to_thread(minio_download_to_file, video_object_key, local_source)
                        video_md5 = await asyncio.to_thread(file_md5, local_source)
                        video_source = local_source

                async def _run_analyzer_stream(source_path: str, selected_imgs: list[str] | None):
                    """在工作线程运行分析器并通过线程安全回调推送进度。"""
                    msg_queue: asyncio.Queue[str] = asyncio.Queue()

                    def _threadsafe_progress(message: str) -> None:
                        loop.call_soon_threadsafe(msg_queue.put_nowait, message)

                    analyzer = FastVideoAnalyzer(
                        source_path,
                        output_dir,
                        config=config,
                        progress_callback=_threadsafe_progress,
                        selected_images=selected_imgs,
                    )
                    run_task = asyncio.create_task(asyncio.to_thread(analyzer.run))
                    while not run_task.done() or not msg_queue.empty():
                        try:
                            msg = await asyncio.wait_for(msg_queue.get(), timeout=0.5)
                            yield json.dumps({"status": "progress", "message": msg}) + "\n"
                        except asyncio.TimeoutError:
                            continue
                    yield ("__RESULT__", run_task.result())

                ai_analysis = None
                async for item in _run_analyzer_stream(video_source, request.selected_images):
                    if isinstance(item, tuple) and item[0] == "__RESULT__":
                        ai_analysis = item[1]
                    else:
                        yield item

                # 若直读 presigned URL 失败，临时下载到本地文件重试一次
                if not ai_analysis and video_object_key:
                    local_fallback_path = os.path.join(temp_out, "fallback_source.mp4")
                    await asyncio.to_thread(minio_download_to_file, video_object_key, local_fallback_path)
                    async for item in _run_analyzer_stream(local_fallback_path, request.selected_images):
                        if isinstance(item, tuple) and item[0] == "__RESULT__":
                            ai_analysis = item[1]
                        else:
                            yield item

                if not ai_analysis:
                    yield json.dumps({"status": "error", "message": "分析失败，无法生成报告"}) + "\n"
                    return

                if config.get("title_preference") == "filename":
                    original_name = ""
                    if video_object_key:
                        original_name = os.path.basename(video_object_key)
                    elif video_url:
                        original_name = unquote(os.path.basename(urlparse(video_url).path or ""))
                    if original_name and isinstance(ai_analysis, dict):
                        ai_analysis["title"] = original_name

                no_subtitles = ai_analysis.get("no_subtitles", False)
                report_content = ""

                yield json.dumps({"status": "progress", "message": "正在上传分析产物到 MinIO..."}) + "\n"
                await asyncio.to_thread(minio_upload_tree, output_dir, minio_object_key("outputs", job_id))

                if not no_subtitles:
                    report_path = os.path.join(output_dir, "final_report.md")
                    if os.path.exists(report_path):
                        with open(report_path, "r", encoding="utf-8") as f:
                            report_content = f.read()

                    for seg in ai_analysis.get("segments", []):
                        if isinstance(seg, dict) and seg.get("image_path"):
                            image_object_key = minio_object_key("outputs", job_id, seg["image_path"])
                            seg["image_object_key"] = image_object_key
                            seg["image_url"] = await asyncio.to_thread(minio_presigned_url, image_object_key)
                            report_content = report_content.replace(f"]({seg['image_path']})", f"]({seg['image_url']})")

                mysql_saved = False
                mysql_error = ""
                try:
                    meta = {
                        "job_id": job_id,
                        "object_key": video_object_key,
                        "video_url": video_url,
                        "video_path": video_object_key or video_ref,
                        "config": sanitize_config(config),
                    }
                    await asyncio.to_thread(
                        _persist_video_analysis,
                        video_md5=video_md5,
                        ai_analysis=ai_analysis,
                        report_content=report_content,
                        source_kind=source_kind,
                        source_ref=source_ref,
                        meta=meta,
                    )
                    mysql_saved = True
                except Exception as db_exc:
                    mysql_error = str(db_exc)
                    logger.warning("保存视频分析到 MySQL 失败: %s", db_exc)

                yield json.dumps(
                    {
                        "status": "success",
                        "report": report_content,
                        "data": ai_analysis,
                        "video_url": video_url,
                        "video_path": video_object_key or video_ref,
                        "object_key": video_object_key,
                        "video_md5": video_md5,
                        "mysql_saved": mysql_saved,
                        "mysql_error": mysql_error,
                        "outputs_base_url": "minio",
                    }
                ) + "\n"
        except Exception as exc:
            logger.exception("视频流式分析异常: %s", exc)
            yield json.dumps({"status": "error", "message": str(exc)}) + "\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _build_analysis_detail_payload(video_md5: str) -> dict | None:
    """在工作线程中加载资产详情并刷新所有 MinIO 预签名链接。"""
    from .mysql_store import load_latest_by_md5

    data = load_latest_by_md5(video_md5)
    if not data:
        return None

    asset = data.get("asset") or {}
    access_url = ""
    try:
        sk = (asset.get("source_kind") or "").strip().lower()
        sr = (asset.get("source_ref") or "").strip()
        if sk == "minio" and sr:
            access_url = minio_presigned_url(sr)
        elif sk == "url" and sr:
            access_url = sr
        elif sk == "local" and sr:
            access_url = f"/{sr.lstrip('/')}" if sr.startswith(("/static/", "static/")) else f"/static/{sr}"
    except Exception:
        access_url = ""
    data["access"] = {"primary_url": access_url}

    artifacts = data.get("artifacts", {})
    fallback_title = (
        (asset.get("display_name") or "").strip()
        or os.path.basename((asset.get("source_ref") or "").replace("\\", "/"))
        or (asset.get("md5") or "").strip()
        or video_md5
    )

    # 同时兼容 meta 与 meta_json 键名，避免 job_id 丢失
    asset_meta = asset.get("meta") if isinstance(asset.get("meta"), dict) else asset.get("meta_json")
    if not isinstance(asset_meta, dict):
        asset_meta = {}
    asset_job_id = asset_meta.get("job_id", "")

    if not asset_job_id and asset.get("source_kind") == "local":
        sr = asset.get("source_ref") or ""
        if sr.startswith("tasks/"):
            parts = sr.split("/")
            if len(parts) >= 2:
                asset_job_id = parts[1]

    is_local = asset.get("source_kind") == "local"

    for item in artifacts.get("ai_analysis", []):
        cj = item.get("json")
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        job_id = meta.get("job_id", "") or asset_job_id

        if isinstance(cj, dict) and not str(cj.get("title") or "").strip():
            cj["title"] = fallback_title

        if isinstance(cj, dict) and isinstance(cj.get("segments"), list):
            for seg in cj["segments"]:
                if not isinstance(seg, dict):
                    continue
                if is_local:
                    if job_id and seg.get("image_path") and not seg.get("image_url", "").startswith("/static/"):
                        rel_path = seg["image_path"].replace("\\", "/")
                        seg["image_url"] = f"/static/tasks/{job_id}/{rel_path}"
                    continue

                iok = seg.get("image_object_key")
                if not iok and job_id and seg.get("image_path"):
                    iok = minio_object_key("outputs", job_id, seg["image_path"])
                    seg["image_object_key"] = iok
                if iok:
                    try:
                        seg["image_url"] = minio_presigned_url(iok)
                    except Exception:
                        pass

    for item in artifacts.get("captured_frames", []):
        cj = item.get("json")
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        job_id = meta.get("job_id", "") or asset_job_id
        if isinstance(cj, list):
            for frame in cj:
                if not isinstance(frame, dict):
                    continue
                if is_local:
                    if frame.get("url") and not frame.get("url", "").startswith("/static/"):
                        ok = frame.get("object_key")
                        if ok and job_id:
                            prefix = f"outputs/{job_id}/"
                            if ok.startswith(prefix):
                                frame["url"] = f"/static/tasks/{job_id}/{ok[len(prefix):]}"
                            elif ok.startswith("outputs/"):
                                frame["url"] = f"/static/{ok.replace('outputs/', 'tasks/', 1)}"
                    continue

                iok = frame.get("object_key")
                if iok:
                    try:
                        frame["url"] = minio_presigned_url(iok)
                    except Exception:
                        pass

    for item in artifacts.get("report_markdown", []):
        content_text = item.get("text") or ""
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        job_id = meta.get("job_id", "") or asset_job_id
        if job_id and content_text:
            def _replace_link(match):
                alt = match.group(1)
                url = match.group(2)
                if not url or url.startswith(("http", "/", "data:", "blob:")):
                    return match.group(0)
                if minio_enabled():
                    try:
                        key = minio_object_key("outputs", job_id, url.replace("\\", "/"))
                        return f"![{alt}]({minio_presigned_url(key)})"
                    except Exception:
                        pass
                return match.group(0)

            item["text"] = re.sub(r"!\[(.*?)\]\((.*?)\)", _replace_link, content_text)

    return data


@router.get("/analysis/by_md5/{video_md5}")
async def get_analysis_by_md5(video_md5: str):
    """按资产 MD5 查询完整分析结果并实时刷新预签名链接。"""
    try:
        data = await asyncio.to_thread(_build_analysis_detail_payload, video_md5)
        if not data:
            raise HTTPException(status_code=404, detail="未找到该 md5 的数据")
        return data
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/analysis/tags")
async def get_all_tags():
    """汇总全库分析标签用于词云展示。"""
    try:
        from .mysql_store import get_all_analysis_tags

        tags = await asyncio.to_thread(get_all_analysis_tags)
        return {"status": "success", "tags": tags}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _build_analysis_list_payload(limit: int, offset: int, folder_id: str | None) -> dict:
    """在工作线程中查询分析资产分页列表并批量签名封面 URL。"""
    from .mysql_store import list_assets_with_artifact

    items = list_assets_with_artifact(
        artifact_type="ai_analysis",
        limit=limit,
        offset=offset,
        folder_id=folder_id,
    )
    for it in items:
        sk = (it.get("source_kind") or "").strip().lower()
        sr = (it.get("source_ref") or "").strip()
        access_url = ""
        try:
            if sk == "minio" and sr:
                access_url = minio_presigned_url(sr)
            elif sk == "url" and sr:
                access_url = sr
            elif sk == "local" and sr:
                access_url = f"/static/{sr}"
        except Exception:
            access_url = ""
        it["access"] = {"primary_url": access_url}

        if not it.get("display_name") and sr:
            it["display_name"] = os.path.basename(sr.replace("\\", "/"))

        cj = it.get("content_json")
        fallback_title = (
            (it.get("display_name") or "").strip()
            or os.path.basename(sr.replace("\\", "/"))
            or (it.get("md5") or "").strip()
        )
        if isinstance(cj, dict) and not str(cj.get("title") or "").strip():
            cj["title"] = fallback_title

        if isinstance(cj, dict) and isinstance(cj.get("segments"), list):
            meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
            job_id = meta.get("job_id", "")
            for seg in cj["segments"]:
                if not isinstance(seg, dict):
                    continue
                iok = seg.get("image_object_key")
                if not iok and job_id and seg.get("image_path"):
                    iok = minio_object_key("outputs", job_id, seg["image_path"])
                    seg["image_object_key"] = iok
                if iok:
                    try:
                        seg["image_url"] = minio_presigned_url(iok)
                    except Exception:
                        pass

    return {"items": items, "limit": limit, "offset": offset}


@router.get("/analysis/list")
async def list_analyses(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    folder_id: str | None = Query(None),
):
    """分页获取已分析的媒体与文档列表。"""
    try:
        return await asyncio.to_thread(_build_analysis_list_payload, limit, offset, folder_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _delete_analysis_sync(video_md5: str) -> dict:
    """级联清理 MySQL 资产记录及 MinIO 对应 outputs/uploads 对象。"""
    from .mysql_store import delete_asset_by_md5, load_latest_by_md5

    data = load_latest_by_md5(video_md5)
    if not data:
        return {"status": "success", "message": "Data not found, nothing to delete"}

    asset = data.get("asset") or {}
    artifacts = data.get("artifacts") or {}

    job_id = ""
    ai_list = artifacts.get("ai_analysis", [])
    if ai_list and isinstance(ai_list[0].get("meta"), dict):
        job_id = ai_list[0]["meta"].get("job_id", "")

    if not job_id:
        asset_meta = asset.get("meta") if isinstance(asset.get("meta"), dict) else asset.get("meta_json")
        if isinstance(asset_meta, dict):
            job_id = asset_meta.get("job_id", "")

    sk = (asset.get("source_kind") or "").strip().lower()
    sr = (asset.get("source_ref") or "").strip()

    if job_id:
        minio_remove_folder(minio_object_key("outputs", job_id))

    if sk == "minio" and sr:
        minio_remove_object(sr)
        jid_from_key = extract_job_id_from_object_key(sr)
        if jid_from_key and (not job_id or jid_from_key == job_id):
            minio_remove_folder(minio_object_key("uploads", jid_from_key))

    delete_asset_by_md5(video_md5)
    return {"status": "success", "message": "Deleted successfully"}


@router.delete("/analysis/{video_md5}")
async def delete_analysis(video_md5: str):
    """删除指定 MD5 资产及其关联的 MinIO 产物与原文件。"""
    try:
        return await asyncio.to_thread(_delete_analysis_sync, video_md5)
    except Exception as exc:
        logger.exception("删除分析记录失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/analysis/{video_md5}/read")
async def mark_analysis_read(video_md5: str):
    """标记指定分析资产为已读。"""
    try:
        from .mysql_store import mark_asset_as_read

        success = await asyncio.to_thread(mark_asset_as_read, video_md5)
        return {"status": "success", "updated": success}
    except Exception as exc:
        logger.warning("标记已读失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
