"""
文档上传、外链导入与 AI 流式分析路由模块。

改进要点：
1. 分块流式落盘上传文件并强制校验最大字节上限（防止大文件一次性 read() 引发 OOM）；
2. 校验允许文档扩展名白名单（.pdf/.docx/.pptx/.txt/.md），彻底封堵向 /static/files/ 写入 .html/.svg 触发同源 XSS；
3. 所有外链下载统一走 async_safe_download_bytes（阻断 SSRF、file://、重定向绕过与超大响应）；
4. 统一复用 config_service、media_utils（解析失败抛异常而非把报错字符串送给 LLM）；
5. 显式关闭 AsyncOpenAI 客户端，并将磁盘复制/MinIO/MySQL 同步操作全部放进线程池。
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
from urllib.parse import urlparse

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from openai import AsyncOpenAI

from .config_service import build_config_model, load_effective_config_dict, sanitize_config
from .media_utils import (
    extract_document_text,
    extract_tags_from_markdown,
    file_md5,
    sanitize_display_title,
)
from .minio_store import minio_enabled, minio_object_key, minio_upload_file
from .mysql_store import save_artifact_by_md5
from .security import (
    ALLOWED_DOCUMENT_EXTS,
    DEFAULT_MAX_FILE_BYTES,
    LEGACY_BINARY_OFFICE_EXTS,
    async_safe_download_bytes,
    is_allowed_extension,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def _infer_ext_from_url(url: str, content_type: str) -> str:
    """从 URL 路径或 Content-Type 推断文档扩展名。"""
    path = urlparse(url).path
    guessed_ext = os.path.splitext(path)[1].lower()
    if guessed_ext:
        return guessed_ext

    ct = (content_type or "").lower()
    if "pdf" in ct:
        return ".pdf"
    if "word" in ct:
        return ".docx"
    if "presentation" in ct or "powerpoint" in ct:
        return ".pptx"
    if "markdown" in ct:
        return ".md"
    if "text" in ct:
        return ".txt"
    return ".txt"


def _infer_filename_from_url(url: str, fallback_ext: str) -> str:
    """从 URL 路径推断安全文档文件名。"""
    base = os.path.basename(urlparse(url).path or "").strip()
    if base:
        if fallback_ext and base.lower().endswith(fallback_ext):
            return base
        if "." not in base and fallback_ext:
            return f"{base}{fallback_ext}"
        return base
    return f"imported{fallback_ext or ''}"


def _validate_document_extension(ext: str) -> str:
    """校验文档扩展名是否在受支持白名单内，拒绝非法及高危脚本类型。"""
    normalized = (ext or "").strip().lower()
    if normalized in LEGACY_BINARY_OFFICE_EXTS:
        raise ValueError(f"暂不支持旧版二进制格式 {normalized}，请先另存为 .docx 或 .pptx")
    if not is_allowed_extension(normalized, ALLOWED_DOCUMENT_EXTS):
        allowed = ", ".join(sorted(ALLOWED_DOCUMENT_EXTS))
        raise ValueError(f"不支持的文件类型: {normalized or 'unknown'}，仅支持 {allowed}")
    return normalized


async def _stream_upload_to_tempfile(upload_file: UploadFile, ext: str, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> str:
    """分块读取上传文件并写入临时文件，严格限制大小避免 OOM。"""
    total = 0
    with tempfile.NamedTemporaryFile(prefix="leader-doc-", suffix=ext, delete=False) as tmp:
        tmp_path = tmp.name
        try:
            while True:
                chunk = await upload_file.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"上传文件超过大小上限 ({max_bytes // (1024 * 1024)} MB)")
                tmp.write(chunk)
        except Exception:
            tmp.close()
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
    return tmp_path


def _store_document_file(tmp_path: str, doc_md5: str, filename: str, ext: str) -> tuple[str, str]:
    """将已校验文档持久化到 MinIO 或本地受控存储目录，返回 (source_kind, source_ref)。"""
    if minio_enabled():
        object_key = minio_object_key("files", doc_md5, filename)
        minio_upload_file(tmp_path, object_key)
        return "minio", object_key

    storage_dir = os.path.join(os.getcwd(), "storage", "files")
    os.makedirs(storage_dir, exist_ok=True)
    local_rel_path = f"files/{doc_md5}{ext}"
    local_abs_path = os.path.join(os.getcwd(), "storage", local_rel_path)
    shutil.copy2(tmp_path, local_abs_path)
    return "local", local_rel_path


def _detect_document_mime(filename: str, ext: str, preferred_ct: str = "") -> str:
    """推断准确的文档 MIME 类型。"""
    mime_type = (preferred_ct or "").strip()
    guessed, _ = mimetypes.guess_type(filename)
    if not mime_type or mime_type.lower() == "application/octet-stream":
        mime_type = (guessed or "").strip() or "application/octet-stream"
    if ext == ".md":
        return "text/markdown"
    if ext == ".txt" and not guessed:
        return "text/plain"
    return mime_type


@router.post("/analyze_file")
async def analyze_file(
    file: UploadFile = File(None),
    config: str = Form(...),
    file_url: str | None = Form(None),
):
    """上传或从安全外链拉取文档，并以流式 NDJSON 返回分析进度与结果。"""

    async def event_generator():
        tmp_path = None
        try:
            try:
                req_cfg = json.loads(config) if config else {}
            except Exception:
                req_cfg = {}
            if not isinstance(req_cfg, dict):
                req_cfg = {}

            config_data = await asyncio.to_thread(load_effective_config_dict, req_cfg, require_llm_key=True)
            conf = build_config_model(config_data, require_llm_key=True)

            if not file and not (file_url or "").strip():
                yield json.dumps({"status": "error", "message": "请上传文件或提供 file_url"}) + "\n"
                return

            remote_content_type = ""
            if file:
                filename = os.path.basename((file.filename or "").replace("\\", "/")).strip() or "document.txt"
                ext = _validate_document_extension(os.path.splitext(filename)[1].lower())
                yield json.dumps({"status": "progress", "message": f"Processing file: {filename}..."}) + "\n"
                tmp_path = await _stream_upload_to_tempfile(file, ext)
            else:
                url = (file_url or "").strip()
                yield json.dumps({"status": "progress", "message": "正在从 URL 下载文件..."}) + "\n"
                content_bytes, remote_content_type, final_url = await async_safe_download_bytes(
                    url,
                    max_bytes=DEFAULT_MAX_FILE_BYTES,
                    timeout_sec=45.0,
                    allow_minio_host=True,
                )
                ext = _infer_ext_from_url(final_url, remote_content_type)
                if ext in (".txt", "") and content_bytes.lstrip().startswith(b"%PDF"):
                    ext = ".pdf"
                ext = _validate_document_extension(ext)
                filename = _infer_filename_from_url(final_url, ext)
                with tempfile.NamedTemporaryFile(prefix="leader-doc-", suffix=ext, delete=False) as tmp:
                    tmp.write(content_bytes)
                    tmp_path = tmp.name

            doc_md5 = await asyncio.to_thread(file_md5, tmp_path)
            source_kind, source_ref_path = await asyncio.to_thread(
                _store_document_file, tmp_path, doc_md5, filename, ext
            )

            yield json.dumps({"status": "progress", "message": "Extracting text content..."}) + "\n"
            text_content = await asyncio.to_thread(extract_document_text, tmp_path, ext)
            if not text_content.strip():
                yield json.dumps({"status": "error", "message": "未能提取到有效正文内容或文档为空"}) + "\n"
                return

            yield json.dumps({"status": "progress", "message": "Analyzing content with LLM..."}) + "\n"
            system_prompt = (
                "You are a helpful assistant that summarizes documents. "
                "Please provide a comprehensive summary of the following content in Markdown format. "
                "IMPORTANT: You MUST answer in Simplified Chinese (简体中文). "
                "Structure it with '## 标题', '## 摘要', '## 关键点', and '## 结论'. "
                "At the very end, ON A NEW LINE, output a section '## Tags' followed by 3-5 keywords separated by commas."
            )
            max_chars = 100000
            truncated_text = text_content[:max_chars]
            if len(text_content) > max_chars:
                truncated_text += "\n...(content truncated)..."

            full_report = ""
            async with AsyncOpenAI(api_key=conf.openai_api_key, base_url=conf.openai_base_url) as client:
                response = await client.chat.completions.create(
                    model=conf.llm_model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"Here is the document content:\n\n{truncated_text}"},
                    ],
                    stream=True,
                )
                async for chunk in response:
                    if chunk.choices and chunk.choices[0].delta.content:
                        full_report += chunk.choices[0].delta.content

            ai_title = ""
            title_match = re.search(r"^##\s*标题\s*\n+(.+?)(?:\n|$)", full_report, re.MULTILINE)
            if title_match:
                ai_title = sanitize_display_title(title_match.group(1))[:80]

            tags = extract_tags_from_markdown(full_report, max_tags=5)
            preferred_ct = (file.content_type if file and file.content_type else remote_content_type) or ""
            mime_type = _detect_document_mime(filename, ext, preferred_ct)

            title_preference = str(config_data.get("title_preference") or "").strip().lower()
            final_title = filename
            if title_preference != "filename" and ai_title:
                final_title = f"{ai_title}{ext}" if ext and not ai_title.lower().endswith(ext) else ai_title

            result_data = {
                "title": final_title,
                "summary": full_report[:200] + "...",
                "segments": [],
                "mind_map": {},
                "raw_transcript": text_content,
                "media_type": "document",
                "mime_type": mime_type,
                "tags": tags,
            }

            try:
                meta = {
                    "config": sanitize_config(config_data),
                    "original_filename": filename,
                }
                if not file and (file_url or "").strip():
                    meta["original_url"] = (file_url or "").strip()

                await asyncio.to_thread(
                    save_artifact_by_md5,
                    video_md5=doc_md5,
                    media_type="document",
                    asset_type="document",
                    mime_type=mime_type,
                    display_name=final_title,
                    source_kind=source_kind,
                    source_ref=source_ref_path,
                    meta=meta,
                    artifact_type="ai_analysis",
                    content_json=result_data,
                    artifact_meta=meta,
                )
                await asyncio.to_thread(
                    save_artifact_by_md5,
                    video_md5=doc_md5,
                    media_type="document",
                    asset_type="document",
                    meta=meta,
                    artifact_type="report_markdown",
                    content_text=full_report,
                    artifact_meta=meta,
                )
                await asyncio.to_thread(
                    save_artifact_by_md5,
                    video_md5=doc_md5,
                    media_type="document",
                    asset_type="document",
                    source_kind=source_kind,
                    source_ref=source_ref_path,
                    meta=meta,
                    artifact_type="raw_transcript",
                    content_text=text_content,
                    artifact_meta=meta,
                )
            except Exception as db_exc:
                logger.warning("保存文档分析结果到 MySQL 失败: %s", db_exc)

            yield json.dumps(
                {
                    "status": "success",
                    "report": full_report,
                    "data": result_data,
                    "video_url": "",
                    "video_md5": doc_md5,
                    "message": "Analysis completed!",
                }
            ) + "\n"
        except Exception as exc:
            logger.exception("文档分析失败: %s", exc)
            yield json.dumps({"status": "error", "message": str(exc)}) + "\n"
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/import_file_url")
async def import_file_url(data: dict):
    """从受安全校验的外链导入文档并提取纯文本。"""
    url = str((data or {}).get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")

    tmp_path = None
    try:
        content, content_type, final_url = await async_safe_download_bytes(
            url,
            max_bytes=DEFAULT_MAX_FILE_BYTES,
            timeout_sec=30.0,
            allow_minio_host=True,
        )
        ext = _infer_ext_from_url(final_url, content_type)
        if ext in (".txt", "") and content.lstrip().startswith(b"%PDF"):
            ext = ".pdf"
        ext = _validate_document_extension(ext)

        with tempfile.NamedTemporaryFile(prefix="leader-imp-", suffix=ext, delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        text = await asyncio.to_thread(extract_document_text, tmp_path, ext)
        return {
            "status": "success",
            "file_url": final_url,
            "file_content": text,
            "file_type": ext,
            "message": "File imported successfully",
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("外链文档导入失败: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
