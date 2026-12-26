"""
外链视频导入路由模块（支持直链下载与 yt-dlp 平台导入）。

改进要点：
1. 在所有下载与探测入口统一执行 validate_outbound_url，彻底堵住 file:// 与 SSRF 漏洞；
2. 直链探测与下载采用安全重定向校验和字节上限控制，防止 OOM 与磁盘打满；
3. 清理冗余的未使用调用并规范异常响应状态码。
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import tempfile
import uuid
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, HTTPException, Request as FastAPIRequest

from .core import env_bool, guess_platform_from_url, normalize_proxy_url, sanitize_stem
from .minio_store import minio_enabled, minio_object_key, minio_upload_file
from .models import ImportVideoUrlRequest
from .security import (
    DEFAULT_MAX_MEDIA_BYTES,
    safe_download_to_file,
    safe_head_content_type,
    validate_outbound_url,
)

try:
    import yt_dlp
except Exception:
    yt_dlp = None

router = APIRouter()
logger = logging.getLogger(__name__)

_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".flv", ".m4v"}
_AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus"}
_CONTENT_TYPE_EXT_MAP = {
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/x-flv": ".flv",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
}


def _env_int(name: str, default: int) -> int:
    """安全读取整型环境变量。"""
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _looks_like_direct_media_url(url: str) -> str:
    """
    通过 URL 后缀或安全 HEAD 请求判断是否为音视频直链，返回 'video' / 'audio' / ''。
    """
    parsed = urlparse(url)
    path = unquote(parsed.path or "").lower()
    if path.endswith(tuple(_VIDEO_EXTS)):
        return "video"
    if path.endswith(tuple(_AUDIO_EXTS)):
        return "audio"

    try:
        ct = safe_head_content_type(url, timeout=10.0)
        if ct.startswith("video/"):
            return "video"
        if ct.startswith("audio/"):
            return "audio"
    except Exception:
        pass
    return ""


def _download_direct_media(url: str, job_dir: str, kind: str) -> tuple[str, str, str]:
    """
    使用带重定向校验与字节上限的流式下载器拉取直链音视频。
    """
    os.makedirs(job_dir, exist_ok=True)
    parsed = urlparse(url)
    base = os.path.basename(unquote(parsed.path or "")) or "video.mp4"
    if len(base) > 120:
        base = base[-120:]

    name_no_q = base.split("?", 1)[0].split("#", 1)[0].strip() or "media"
    title = os.path.splitext(name_no_q)[0] or "media"
    url_ext = os.path.splitext(name_no_q)[1].strip().lower()

    temp_download = os.path.join(job_dir, "direct_download.tmp")
    raw_ct = safe_download_to_file(
        url,
        temp_download,
        max_bytes=DEFAULT_MAX_MEDIA_BYTES,
        timeout=60.0,
    )
    ct = (raw_ct or "").split(";", 1)[0].strip().lower()

    content_type = "video/mp4" if kind == "video" else "audio/mpeg"
    if (kind == "video" and ct.startswith("video/")) or (kind == "audio" and ct.startswith("audio/")):
        content_type = ct

    allow_ext = _VIDEO_EXTS if kind == "video" else _AUDIO_EXTS
    fallback_ext = ".mp4" if kind == "video" else ".mp3"
    ext = url_ext if url_ext in allow_ext else _CONTENT_TYPE_EXT_MAP.get(content_type, fallback_ext)

    filename = sanitize_stem(title) + ext
    out_path = os.path.join(job_dir, filename)
    os.replace(temp_download, out_path)
    return out_path, title, content_type


def _yt_dlp_download(url: str, job_dir: str) -> tuple[str, str]:
    """
    调用 yt-dlp 下载视频平台媒体至临时目录，并返回 (本地路径, 标题)。
    """
    if yt_dlp is None:
        raise RuntimeError("缺少 yt-dlp 依赖，请先 pip install yt-dlp")

    os.makedirs(job_dir, exist_ok=True)
    before = set(os.listdir(job_dir))
    outtmpl = os.path.join(job_dir, "download.%(ext)s")
    proxy = normalize_proxy_url(os.getenv("YTDLP_PROXY", "") or os.getenv("YT_DLP_PROXY", ""))

    ydl_opts = {
        "format": "bestvideo+bestaudio/best",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
        "windowsfilenames": True,
        "socket_timeout": _env_int("YTDLP_SOCKET_TIMEOUT", 30),
        "retries": _env_int("YTDLP_RETRIES", 10),
        "fragment_retries": _env_int("YTDLP_FRAGMENT_RETRIES", 10),
        "max_filesize": DEFAULT_MAX_MEDIA_BYTES,
    }
    if proxy:
        ydl_opts["proxy"] = proxy
    if env_bool("YTDLP_FORCE_IPV4", False):
        ydl_opts["force_ipv4"] = True
    impersonate = (os.getenv("YTDLP_IMPERSONATE", "") or "").strip()
    if impersonate:
        ydl_opts["impersonate"] = impersonate

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    title = str(info.get("title") or "").strip() if isinstance(info, dict) else ""
    after = set(os.listdir(job_dir))
    created = [fn for fn in (after - before) if fn and not fn.endswith((".part", ".ytdl", ".tmp"))]
    candidates = [os.path.join(job_dir, fn) for fn in created if os.path.isfile(os.path.join(job_dir, fn))]
    if not candidates:
        for ext in ("mp4", "mkv", "webm", "mov", "flv"):
            p = os.path.join(job_dir, f"download.{ext}")
            if os.path.isfile(p):
                candidates.append(p)

    if not candidates:
        raise RuntimeError("yt-dlp 下载失败：未找到输出文件")

    mp4s = [p for p in candidates if p.lower().endswith(".mp4")]
    pick = mp4s[0] if mp4s else max(candidates, key=lambda p: os.path.getsize(p) if os.path.exists(p) else 0)
    return pick, (title or "video")


def import_video_from_url(url: str) -> dict:
    """
    校验并从安全外链导入音视频至 MinIO。
    """
    safe_url = validate_outbound_url(url)
    job_id = str(uuid.uuid4())
    platform = guess_platform_from_url(safe_url)

    if not minio_enabled():
        raise RuntimeError("MinIO 未启用，无法导入视频")

    with tempfile.TemporaryDirectory(prefix="leader-yt-") as job_dir:
        try:
            content_type = "video/mp4"
            media_type = "video"
            direct_kind = _looks_like_direct_media_url(safe_url)
            if direct_kind:
                media_type = direct_kind
                output_path, title, content_type = _download_direct_media(safe_url, job_dir, direct_kind)
                filename = os.path.basename(output_path)
            else:
                downloaded_path, yt_title = _yt_dlp_download(safe_url, job_dir)
                title = yt_title
                ext = os.path.splitext(downloaded_path)[1].strip().lower()
                if ext in _AUDIO_EXTS:
                    media_type = "audio"
                elif ext in _VIDEO_EXTS:
                    media_type = "video"
                filename = sanitize_stem(title) + (ext or ".mp4")
                output_path = os.path.join(job_dir, filename)
                if os.path.abspath(downloaded_path) != os.path.abspath(output_path):
                    os.replace(downloaded_path, output_path)
                guessed = mimetypes.guess_type(output_path)[0] or ""
                if guessed:
                    content_type = guessed
        except Exception as exc:
            proxy = normalize_proxy_url(os.getenv("YTDLP_PROXY", "") or os.getenv("YT_DLP_PROXY", ""))
            hint = ""
            if platform == "youtube" and not proxy:
                hint = "（YouTube 可能需要代理，可在 .env 配置 YTDLP_PROXY=http://127.0.0.1:7897）"
            raise RuntimeError(f"URL 导入失败: {exc}{hint}") from exc

        video_object_key = minio_object_key("uploads", job_id, filename)
        minio_video_url = minio_upload_file(output_path, video_object_key, content_type=content_type)
        return {
            "job_id": job_id,
            "filename": filename,
            "video_path": video_object_key,
            "video_url": minio_video_url,
            "title": title,
            "platform": platform,
            "source_url": safe_url,
            "object_key": video_object_key,
            "media_type": media_type,
        }


@router.post("/import_video_url")
async def import_video_url(req: FastAPIRequest, request: ImportVideoUrlRequest):
    """URL 导入视频 HTTP 入口。"""
    try:
        return await asyncio.to_thread(import_video_from_url, request.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("导入外链视频失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
