"""
后台异步任务消费 Worker 模块（处理视频/音频与文档批量队列）。

改进要点：
1. 所有外链下载统一执行安全校验，彻底封堵 file:// 本地文件读取与内网 SSRF；
2. 补全 process_video_task 对 MinIO 对象路径的支持，且不再重复上传已有 MinIO 原文件；
3. 记录真实的下载文件后缀、媒体类型与 MIME 类型（修复硬编码 source.mp4 / video/mp4 导致 404）；
4. 为后台视频任务补全 raw_transcript 与 subtitle_lines 持久化；
5. 持久化 meta 前统一执行 sanitize_config() 脱敏并移除明文配置打印，杜绝 API Key 泄露；
6. 关联 task_store 运行句柄支持真取消，全部同步 I/O 下沉线程池并正确关闭 AsyncOpenAI 客户端。
"""

from __future__ import annotations

import asyncio
import glob
import logging
import mimetypes
import os
import re
import tempfile
import uuid
from urllib.parse import unquote, urlparse

from openai import AsyncOpenAI

from fast_video_summary import FastVideoAnalyzer

from .config_service import build_config_model, load_effective_config_dict, mask_secret_preview, sanitize_config
from .core import normalize_proxy_url
from .media_utils import (
    extract_document_text,
    extract_tags_from_markdown,
    file_md5,
    looks_like_bv_id,
    sanitize_display_title,
)
from .minio_store import (
    extract_job_id_from_object_key,
    minio_download_to_file,
    minio_enabled,
    minio_object_key,
    minio_upload_tree,
    normalize_video_object_key,
)
from .mysql_store import save_artifact_by_md5
from .security import (
    ALLOWED_DOCUMENT_EXTS,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_MEDIA_BYTES,
    is_allowed_extension,
    safe_download_to_file,
    validate_outbound_url,
)
from .task_store import (
    TaskStatus,
    clear_running_handle,
    get_task_queue,
    register_running_handle,
    tasks,
)

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

logger = logging.getLogger(__name__)

_AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus"}


def _download_video_smart(url: str, output_path: str, progress_callback=None) -> str:
    """
    从受校验的安全外链下载音视频：
    - 常见视频站点优先使用 yt-dlp；
    - 其余直链使用带重定向和大小上限校验的 safe_download_to_file。
    """
    safe_url = validate_outbound_url(url, allow_minio_host=True)
    parsed = urlparse(safe_url)
    host = (parsed.hostname or "").lower()

    use_ytdlp = yt_dlp is not None and any(
        domain in host for domain in ("bilibili.com", "b23.tv", "youtube.com", "youtu.be", "vimeo.com")
    )

    if use_ytdlp:
        base_path = os.path.splitext(output_path)[0]
        proxy = normalize_proxy_url(os.getenv("YTDLP_PROXY", "") or os.getenv("YT_DLP_PROXY", ""))
        ydl_opts = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "outtmpl": base_path + ".%(ext)s",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "max_filesize": DEFAULT_MAX_MEDIA_BYTES,
        }
        if proxy:
            ydl_opts["proxy"] = proxy

        if progress_callback:
            def _hook(d):
                if d.get("status") == "downloading":
                    try:
                        p = str(d.get("_percent_str", "0%")).replace("%", "").strip()
                        progress_callback(float(p))
                    except Exception:
                        pass

            ydl_opts["progress_hooks"] = [_hook]

        try:
            logger.info("使用 yt-dlp 下载视频: %s", safe_url)
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(safe_url, download=True)
                if isinstance(info, dict) and "entries" in info and info["entries"]:
                    info = info["entries"][0]

                ext = (info.get("ext") or "mp4") if isinstance(info, dict) else "mp4"
                final_path = f"{base_path}.{ext}"
                if not os.path.exists(final_path):
                    candidates = [p for p in glob.glob(f"{base_path}.*") if not p.endswith((".part", ".ytdl", ".tmp"))]
                    if candidates:
                        final_path = candidates[0]
                if os.path.exists(final_path):
                    return final_path
        except Exception as exc:
            logger.warning("yt-dlp 下载失败，尝试直链回退: %s", exc)

    safe_download_to_file(
        safe_url,
        output_path,
        max_bytes=DEFAULT_MAX_MEDIA_BYTES,
        timeout=120.0,
        allow_minio_host=True,
    )
    return output_path


def _parse_subtitle_lines(raw_transcript: str) -> list[dict]:
    """将带时间戳的原始字幕文本解析为结构化字幕数组。"""
    lines: list[dict] = []
    for ln in str(raw_transcript or "").splitlines():
        m = re.match(r"^\[(\d+(?:\.\d+)?)s\]\s*(.*)$", ln.strip())
        if m:
            lines.append({"timestamp": float(m.group(1)), "text": m.group(2)})
    return lines


async def worker_loop():
    """后台任务队列消费主循环，支持任务取消与异常恢复。"""
    logger.info("后台任务 Worker 已启动")
    task_queue = get_task_queue()

    while True:
        try:
            task_id = await task_queue.get()
            task = tasks.get(task_id)
            if not task or task.status != TaskStatus.PENDING:
                task_queue.task_done()
                continue

            logger.info("开始执行后台任务: id=%s type=%s", task_id, task.type)
            task.status = TaskStatus.RUNNING
            task.update_progress(5, "Task started.")
            await asyncio.to_thread(task.save)

            coro = process_file_task(task) if task.type in ("file", "document") else process_video_task(task)
            exec_task = asyncio.create_task(coro)
            register_running_handle(task_id, exec_task)
            try:
                await exec_task
                if task.status != TaskStatus.CANCELLED:
                    task.status = TaskStatus.COMPLETED
                    task.update_progress(100, "Task completed successfully.")
                    await asyncio.to_thread(task.save)
            except asyncio.CancelledError:
                if task.status == TaskStatus.CANCELLED:
                    logger.info("后台任务已被用户取消: %s", task_id)
                else:
                    raise
            except Exception as exc:
                logger.exception("后台任务 %s 执行失败: %s", task_id, exc)
                task.status = TaskStatus.FAILED
                task.error = str(exc)
                task.append_log(f"Error: {exc}")
                await asyncio.to_thread(task.save)
            finally:
                clear_running_handle(task_id)
                task_queue.task_done()
        except asyncio.CancelledError:
            logger.info("后台任务 Worker 已停止")
            break
        except Exception as exc:
            logger.exception("后台任务 Worker 循环异常: %s", exc)
            await asyncio.sleep(1)


async def process_file_task(task) -> None:
    """后台文档任务处理管线：安全下载 -> 文本抽取 -> LLM 总结 -> 脱敏入库。"""
    task.append_log("Downloading file...")
    url = (task.url or "").strip()

    task_cfg = await asyncio.to_thread(load_effective_config_dict, task.config, require_llm_key=True)
    conf = build_config_model(task_cfg, require_llm_key=True)

    title_preference = str(task_cfg.get("title_preference") or "").strip().lower()
    if title_preference not in ("ai", "filename"):
        title_preference = "ai"

    parsed = urlparse(url)
    is_http = parsed.scheme in ("http", "https")
    url_path = parsed.path if is_http else url
    ext = os.path.splitext(url_path)[1].lower() if "." in url_path else ""
    if ext:
        ext = ext.split("?", 1)[0].split("#", 1)[0]
    if not ext:
        ext = ".txt"
    if not is_allowed_extension(ext, ALLOWED_DOCUMENT_EXTS):
        raise ValueError(f"不支持的文档格式: {ext}")

    with tempfile.NamedTemporaryFile(prefix="leader-ftask-", suffix=ext, delete=False) as tmp:
        tmp_path = tmp.name

    try:
        if not is_http:
            if parsed.scheme:
                raise ValueError(f"不支持的协议: {parsed.scheme}")
            if not minio_enabled():
                raise RuntimeError("MinIO 未启用，无法读取对象存储中的文档")
            safe_key = normalize_video_object_key(url) if not url.startswith("files/") else url
            await asyncio.to_thread(minio_download_to_file, safe_key, tmp_path)
            source_kind = "minio"
            source_ref = safe_key
        else:
            await asyncio.to_thread(
                safe_download_to_file,
                url,
                tmp_path,
                max_bytes=DEFAULT_MAX_FILE_BYTES,
                timeout=60.0,
                allow_minio_host=True,
            )
            source_kind = "url"
            source_ref = url

        task.update_progress(20, "File downloaded. Calculating MD5...")
        doc_md5 = await asyncio.to_thread(file_md5, tmp_path)

        size_bytes = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        size_mb = float(size_bytes) / (1024.0 * 1024.0) if size_bytes else 0.0
        extract_timeout_s = 30 if ext in (".txt", ".md") else (300 if ext == ".pdf" and size_mb >= 30 else 180)
        task.update_progress(30, f"Extracting text... ({ext}, {size_mb:.1f}MB)")
        await asyncio.to_thread(task.save)

        try:
            text_content = await asyncio.wait_for(
                asyncio.to_thread(extract_document_text, tmp_path, ext),
                timeout=extract_timeout_s,
            )
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"Extracting text timed out after {extract_timeout_s}s: {ext}") from exc

        if not text_content.strip():
            if ext == ".pdf":
                raise RuntimeError("PDF 未提取到文本（可能是扫描件/加密/无文本层），请换可复制文本的 PDF 或先转为 txt/docx")
            raise RuntimeError("Failed to extract text or file is empty.")

        task.update_progress(50, "Analyzing content with LLM...")
        await asyncio.to_thread(task.save)

        system_prompt = (
            "你是一个擅长总结文档的助手。请用 Markdown 对以下内容做结构化总结，必须使用简体中文。"
            "结构必须包含：'## 标题'、'## 摘要'、'## 关键点'、'## 结论'。"
            "'## 标题' 下面只允许一行短标题。"
            "在文章末尾另起一段输出 '## 标签'，给出 3-5 个关键词，用逗号分隔。"
        )
        max_chars = 100000
        truncated_text = text_content[:max_chars]
        if len(text_content) > max_chars:
            truncated_text += "\n...(content truncated)..."

        async with AsyncOpenAI(api_key=conf.openai_api_key, base_url=conf.openai_base_url) as client:
            response = await client.chat.completions.create(
                model=conf.llm_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Here is the document content:\n\n{truncated_text}"},
                ],
                stream=False,
            )
            full_report = response.choices[0].message.content or ""

        task.update_progress(90, "Saving results...")

        filename = unquote(os.path.basename(url_path.replace("\\", "/"))).strip() or f"document{ext}"
        display_name = filename
        if title_preference == "ai":
            match = re.search(r"##\s*标题\s*(.*?)(?=\n##|\Z)", full_report, re.DOTALL | re.IGNORECASE)
            ai_title = sanitize_display_title(match.group(1))[:80] if match else ""
            if ai_title:
                display_name = ai_title

        tags = extract_tags_from_markdown(full_report, max_tags=5)
        meta = {
            "config": sanitize_config(conf.model_dump()),
            "original_filename": filename,
            "job_id": task.id,
        }

        mime_type, _ = mimetypes.guess_type(url_path)
        if ext == ".md":
            mime_type = "text/markdown"
        if not mime_type:
            mime_type = "application/octet-stream"

        await asyncio.to_thread(
            save_artifact_by_md5,
            video_md5=doc_md5,
            media_type="document",
            asset_type="document",
            mime_type=mime_type,
            display_name=display_name,
            source_kind=source_kind,
            source_ref=source_ref,
            meta=meta,
            artifact_type="ai_analysis",
            artifact_version=1,
            content_json={
                "title": display_name,
                "summary": full_report[:200] + "...",
                "tags": tags,
                "raw_transcript": text_content,
                "media_type": "document",
            },
            artifact_meta=meta,
        )
        await asyncio.to_thread(
            save_artifact_by_md5,
            video_md5=doc_md5,
            media_type="document",
            asset_type="document",
            source_kind=source_kind,
            source_ref=source_ref,
            meta=meta,
            artifact_type="report_markdown",
            artifact_version=1,
            content_text=full_report,
            artifact_meta=meta,
        )
        await asyncio.to_thread(
            save_artifact_by_md5,
            video_md5=doc_md5,
            media_type="document",
            asset_type="document",
            source_kind=source_kind,
            source_ref=source_ref,
            meta=meta,
            artifact_type="raw_transcript",
            artifact_version=1,
            content_text=text_content,
            artifact_meta=meta,
        )
        task.result = {"md5": doc_md5}
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


async def process_video_task(task) -> None:
    """后台音视频任务处理管线：支持 MinIO 对象键与安全外链，并完整持久化全部产物。"""
    video_ref = (task.url or "").strip()
    task_cfg = await asyncio.to_thread(load_effective_config_dict, task.config, require_llm_key=True)
    conf = build_config_model(task_cfg, require_llm_key=True)

    title_preference = str(task_cfg.get("title_preference") or "").strip().lower()
    if title_preference not in ("ai", "filename"):
        title_preference = "ai"
    source_title = str(task_cfg.get("source_title") or "").strip()

    config_dict = conf.model_dump()
    config_dict["title_preference"] = title_preference
    if source_title:
        config_dict["source_title"] = source_title

    masked_key = mask_secret_preview(conf.openai_api_key)
    logger.info("后台视频任务配置: task=%s config=%s", task.id, sanitize_config(config_dict))
    task.append_log(f"Config: Model={conf.llm_model}, Key={masked_key}")

    parsed = urlparse(video_ref)
    is_http = parsed.scheme in ("http", "https")
    if not is_http and parsed.scheme:
        raise ValueError(f"不支持的视频 URL 协议: {parsed.scheme}")

    use_minio = minio_enabled()
    minio_source_key = ""
    if is_http:
        job_id = str(uuid.uuid4())
    else:
        if not use_minio:
            raise RuntimeError("MinIO 未启用，无法读取对象存储中的视频")
        minio_source_key = normalize_video_object_key(video_ref)
        job_id = extract_job_id_from_object_key(minio_source_key) or str(uuid.uuid4())

    with tempfile.TemporaryDirectory(prefix="leader-task-") as base_dir:
        output_dir = os.path.join(base_dir, job_id)
        os.makedirs(output_dir, exist_ok=True)

        # 1. 下载音视频源：若原本已在 MinIO uploads/ 下，下载到 output_dir 之外避免二次上传
        task.append_log("Downloading media...")
        if minio_source_key:
            src_ext = os.path.splitext(minio_source_key)[1].lower() or ".mp4"
            local_source = os.path.join(base_dir, f"source{src_ext}")
            await asyncio.to_thread(minio_download_to_file, minio_source_key, local_source)
        else:
            local_source_target = os.path.join(output_dir, "source.mp4")

            def _download_progress(pct):
                try:
                    task.update_progress(5 + int(float(pct) * 0.1))
                except Exception:
                    pass

            local_source = await asyncio.to_thread(
                _download_video_smart,
                video_ref,
                local_source_target,
                _download_progress,
            )

        if not os.path.exists(local_source):
            raise RuntimeError("媒体文件下载后未找到本地文件")

        task.update_progress(15, "Calculating MD5...")
        await asyncio.to_thread(task.save)
        video_md5 = await asyncio.to_thread(file_md5, local_source)

        task.update_progress(20, "Starting analysis model...")
        await asyncio.to_thread(task.save)

        def _progress_cb(msg: str) -> None:
            pct = task.progress
            if "Transcribing" in msg or "转录" in msg:
                pct = max(pct, 30)
            elif "LLM" in msg:
                pct = max(pct, 60)
            elif "Summary" in msg or "摘要" in msg:
                pct = max(pct, 80)
            elif "Report" in msg or "报告" in msg:
                pct = max(pct, 90)
            task.update_progress(pct, msg)

        analyzer = FastVideoAnalyzer(local_source, output_dir, config=config_dict, progress_callback=_progress_cb)
        ai_analysis = await asyncio.to_thread(analyzer.run)
        if not ai_analysis:
            raise RuntimeError("Analysis returned no results")

        task.update_progress(92, "Uploading results...")
        if use_minio:
            await asyncio.to_thread(minio_upload_tree, output_dir, minio_object_key("outputs", job_id))

        report_path = os.path.join(output_dir, "final_report.md")
        report_content = ""
        if os.path.exists(report_path):
            with open(report_path, "r", encoding="utf-8") as f:
                report_content = f.read()

        for seg in ai_analysis.get("segments", []):
            if isinstance(seg, dict) and seg.get("image_path"):
                rel_path = seg["image_path"].replace("\\", "/")
                if use_minio:
                    seg["image_object_key"] = minio_object_key("outputs", job_id, rel_path)
                    seg["image_url"] = rel_path
                else:
                    seg["image_url"] = ""

        # 2. 解析真实文件名、媒体类型与 MIME（避免非 mp4 视频写死 source.mp4）
        actual_filename = os.path.basename(local_source)
        actual_ext = os.path.splitext(actual_filename)[1].lower()
        detected_media_type = str(ai_analysis.get("media_type") or "").strip() or (
            "audio" if actual_ext in _AUDIO_EXTS else "video"
        )
        detected_mime, _ = mimetypes.guess_type(actual_filename)
        if not detected_mime:
            detected_mime = "audio/mpeg" if detected_media_type == "audio" else "video/mp4"

        url_path = (parsed.path if is_http else video_ref).replace("\\", "/")
        original_filename = unquote(os.path.basename(url_path.rstrip("/")) or actual_filename)

        display_name = original_filename
        ai_title = sanitize_display_title(str(ai_analysis.get("title") or ""))[:80]
        if not ai_title:
            match = re.search(r"##\s*标题\s*(.*?)(?=\n##|\Z)", report_content, re.DOTALL | re.IGNORECASE)
            ai_title = sanitize_display_title(match.group(1))[:80] if match else ""

        source_title_sanitized = sanitize_display_title(source_title)[:80] if source_title else ""
        if (
            title_preference == "ai"
            and source_title_sanitized
            and not looks_like_bv_id(source_title_sanitized)
            and (not ai_title or looks_like_bv_id(ai_title) or ai_title.lower().startswith("http"))
        ):
            ai_title = source_title_sanitized
        if title_preference == "ai" and ai_title:
            display_name = ai_title

        ai_analysis["title"] = display_name
        if ai_title:
            ai_analysis["ai_title"] = ai_title

        meta = {
            "config": sanitize_config(config_dict),
            "original_filename": original_filename,
            "ai_title": ai_title,
            "job_id": job_id,
        }

        if use_minio:
            saved_source_kind = "minio"
            saved_source_ref = minio_source_key or minio_object_key("outputs", job_id, actual_filename)
        else:
            saved_source_kind = "none"
            saved_source_ref = ""

        task.append_log("Saving to database...")
        await asyncio.to_thread(
            save_artifact_by_md5,
            video_md5=video_md5,
            media_type=detected_media_type,
            asset_type=detected_media_type,
            mime_type=detected_mime,
            display_name=display_name,
            source_kind=saved_source_kind,
            source_ref=saved_source_ref,
            meta=meta,
            artifact_type="ai_analysis",
            content_json=ai_analysis,
            artifact_meta=meta,
        )
        await asyncio.to_thread(
            save_artifact_by_md5,
            video_md5=video_md5,
            meta=meta,
            artifact_type="report_markdown",
            content_text=report_content,
            artifact_meta=meta,
        )

        # 补全字幕原始文本与结构化字幕行持久化，与同步分析接口保持一致
        raw_transcript = ai_analysis.get("raw_transcript")
        if raw_transcript:
            await asyncio.to_thread(
                save_artifact_by_md5,
                video_md5=video_md5,
                media_type=detected_media_type,
                asset_type=detected_media_type,
                source_kind=saved_source_kind,
                source_ref=saved_source_ref,
                meta=meta,
                artifact_type="raw_transcript",
                content_text=str(raw_transcript),
                artifact_meta=meta,
            )
            subtitle_lines = _parse_subtitle_lines(str(raw_transcript))
            if subtitle_lines:
                await asyncio.to_thread(
                    save_artifact_by_md5,
                    video_md5=video_md5,
                    media_type=detected_media_type,
                    asset_type=detected_media_type,
                    source_kind=saved_source_kind,
                    source_ref=saved_source_ref,
                    meta=meta,
                    artifact_type="subtitle_lines",
                    content_json={"lines": subtitle_lines},
                    artifact_meta=meta,
                )

        captured_frames = [
            {
                "url": seg.get("image_url", ""),
                "timestamp": seg.get("timestamp", 0),
                "object_key": seg.get("image_object_key", ""),
            }
            for seg in ai_analysis.get("segments", [])
            if isinstance(seg, dict) and seg.get("image_path")
        ]
        if captured_frames:
            await asyncio.to_thread(
                save_artifact_by_md5,
                video_md5=video_md5,
                media_type=detected_media_type,
                asset_type=detected_media_type,
                source_kind=saved_source_kind,
                source_ref=saved_source_ref,
                meta=meta,
                artifact_type="captured_frames",
                content_json=captured_frames,
                artifact_meta=meta,
            )

        task.result = {"md5": video_md5, "job_id": job_id}
