"""
课件截图 OCR 路由与识别引擎模块（支持远程 VL 模型与本地 Tesseract）。

改进要点：
1. 接入 safe_download_bytes（放行配置内 MinIO 主机，拦截非 HTTP 协议与内网 SSRF）；
2. 限制单批最多处理 50 张图片，并使用有界线程池并行执行，显著提速；
3. 显式关闭 OpenAI 客户端释放连接池；
4. 统一使用 config_service，并将同步 DB 写入下沉至线程池。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, HTTPException
from openai import OpenAI

from .config_service import build_config_model, sanitize_config
from .models import ConfigModel, CoursewareOcrRequest
from .security import DEFAULT_MAX_IMAGE_BYTES, safe_download_bytes

router = APIRouter()
logger = logging.getLogger(__name__)

# 单次批量 OCR 请求图片数量与并发上限
MAX_OCR_ITEMS_PER_REQUEST = 50
OCR_MAX_WORKERS = 4


def _encode_image_to_base64(image_path: str) -> str:
    """将本地图片编码为 base64 字符串。"""
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def _resolve_vl_client_params(config: ConfigModel) -> tuple[str, str, str]:
    """解析 VL 模型调用所需 (api_key, base_url, model)。"""
    api_key = config.vl_api_key if config.vl_api_key else config.openai_api_key
    base_url = config.vl_base_url if config.vl_base_url else config.openai_base_url
    model = config.vl_model
    if not api_key:
        raise ValueError("API Key is required for VL model")
    return api_key, base_url, model


def analyze_image_with_vl_model(config: ConfigModel, image_path: str, prompt: str = "OCR:") -> str:
    """使用视觉语言模型（VL）识别本地图片文本。"""
    api_key, base_url, model = _resolve_vl_client_params(config)
    base64_image = _encode_image_to_base64(image_path)
    mime_type, _ = mimetypes.guess_type(image_path)
    if not mime_type or not mime_type.startswith("image"):
        mime_type = "image/jpeg"

    with OpenAI(api_key=api_key, base_url=base_url) as client:
        response = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{base64_image}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        )
        return response.choices[0].message.content or ""


def analyze_image_with_vl_model_bytes(
    config: ConfigModel,
    image_bytes: bytes,
    mime_type: str,
    prompt: str = "OCR:",
    client: OpenAI | None = None,
) -> str:
    """使用 VL 模型识别内存图片字节（支持复用外部 client 以减少连接建连开销）。"""
    api_key, base_url, model = _resolve_vl_client_params(config)
    base64_image = base64.b64encode(image_bytes).decode("utf-8")
    mt = (mime_type or "").strip().lower()
    if not mt.startswith("image/"):
        mt = "image/jpeg"

    def _invoke(openai_client: OpenAI) -> str:
        response = openai_client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:{mt};base64,{base64_image}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        )
        return response.choices[0].message.content or ""

    if client is not None:
        return _invoke(client)
    with OpenAI(api_key=api_key, base_url=base_url) as own_client:
        return _invoke(own_client)


def tesseract_ocr_file(image_path: str) -> str:
    """调用本机 tesseract CLI 识别本地图片，并设置执行超时防止子进程挂死。"""
    exe = shutil.which("tesseract")
    if not exe:
        raise RuntimeError("未找到 tesseract 可执行文件，请安装 Tesseract 并加入 PATH")

    lang = (os.getenv("TESSERACT_LANG", "") or "").strip() or "chi_sim+eng"
    tessdata_dir = (os.getenv("TESSDATA_PREFIX", "") or "").strip()
    if not tessdata_dir:
        tessdata_dir = os.path.join(os.getcwd(), "model", "tessdata")

    cmd = [exe, image_path, "stdout", "-l", lang, "--oem", "1", "--psm", "6"]
    if tessdata_dir and os.path.isdir(tessdata_dir):
        cmd.extend(["--tessdata-dir", tessdata_dir])

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(err or f"Tesseract 运行失败，退出码 {proc.returncode}")
    return (proc.stdout or "").strip()


def tesseract_ocr_bytes(image_bytes: bytes, mime_type: str) -> str:
    """将内存图片写入临时文件并调用本地 Tesseract 识别，结束后立即清理临时文件。"""
    mt = (mime_type or "").split(";", 1)[0].strip().lower()
    suffix = ".png" if mt == "image/png" else ".jpg"
    with tempfile.NamedTemporaryFile(prefix="leader-ocr-", suffix=suffix, delete=False) as tf:
        tmp_path = tf.name
        tf.write(image_bytes)
        tf.flush()
    try:
        return tesseract_ocr_file(tmp_path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def download_image_bytes(url: str) -> tuple[bytes, str]:
    """安全下载图片字节（放行配置的 MinIO 主机，拦截私网 SSRF 与超大响应）。"""
    timeout_s = float(os.getenv("OCR_IMAGE_DOWNLOAD_TIMEOUT", "20"))
    max_bytes = int(os.getenv("OCR_MAX_IMAGE_BYTES", str(DEFAULT_MAX_IMAGE_BYTES)))
    return safe_download_bytes(url, max_bytes=max_bytes, timeout=timeout_s, allow_minio_host=True)


OCR_PROMPT = """
**任务要求** 
请作为专业级OCR处理引擎，对输入的图像执行以下精准操作： 

**核心功能** 

1. **多字体解析** 
   - 准确识别20+中文字体（如宋体、黑体、楷体等）及15+英文字体（如Arial、Times New Roman等）。 
2. **版式还原技术** 
   - 自动检测文本方向（支持0-360度旋转校正）。 
   - 保留段落间距（精度±1像素），还原原始分栏结构。 
   - 支持复杂版式解析，包括混合布局、倾斜文本及分栏页面。 
3. **智能纠错系统** 
   - 模糊文本增强处理（当分辨率低于150dpi时自动启用）。 
   - 相似字符差分校验（如0/O、1/l/i等，自动进行上下文校正）。 
   - 搭载智能语言模型，自动纠正常见拼写和语法错误。 
4. **格式识别与还原** 
   - **代码块**：支持Markdown格式代码块的识别，自动识别代码块的起始和结束标记（如```），并保留代码块内的格式、缩进和注释。 
   - **标题**：识别各级标题（如#、##、###等），并保留其格式。 
   - **列表**：支持有序列表（如1.、a.）和无序列表（如-、*）的识别，保留列表结构。 
   - **引用**：识别引用文本（如>），并保留其格式。 
   - **加粗与斜体**：识别加粗（如**bold**）和斜体（如*italic*）文本，并保留其格式。 
   - **表格**：支持Markdown格式表格的识别，保留表格结构和对齐方式。 

**输出规范** 
- 不添加识别置信度说明，不修改原始内容顺序。 
- 不要将整个输出包裹在代码块围栏（```）中；仅当原图内容本身是代码块时才保留围栏。表格请输出标准 Markdown 表格（`|` + `---` 分隔行）。 
- 输出仅为OCR后的原始文本，确保无任何附加信息，完全保留原格式。 
"""


def _process_single_ocr_item(item, config: ConfigModel, engine: str, shared_client: OpenAI | None) -> dict:
    """处理单张课件截图的下载与 OCR 识别。"""
    try:
        parsed = urlparse(item.url)
        image_bytes, content_type = download_image_bytes(item.url)
        mime_type = (content_type.split(";", 1)[0].strip() if content_type else "").lower()
        if not mime_type.startswith("image/"):
            guessed = mimetypes.guess_type(unquote(parsed.path or ""))[0] or ""
            mime_type = guessed.lower() if guessed else "image/jpeg"

        if engine == "tesseract":
            text = tesseract_ocr_bytes(image_bytes, mime_type=mime_type)
        else:
            text = analyze_image_with_vl_model_bytes(
                config,
                image_bytes,
                mime_type=mime_type,
                prompt=OCR_PROMPT,
                client=shared_client,
            )
    except Exception as exc:
        logger.warning("OCR 识别失败 (%s): %s", item.url, exc)
        text = f"[Error: {exc}]"

    return {
        "timestamp": float(item.timestamp),
        "name": item.name,
        "url": item.url,
        "text": text,
    }


def _run_ocr_batch(items: list, config: ConfigModel) -> list[dict]:
    """并发执行整批图片 OCR，并在批次结束后统一释放客户端连接池。"""
    engine = (getattr(config, "ocr_engine", "") or "vl").strip().lower()
    worker_count = min(OCR_MAX_WORKERS, max(1, len(items)))

    shared_client: OpenAI | None = None
    if engine != "tesseract":
        api_key, base_url, _ = _resolve_vl_client_params(config)
        shared_client = OpenAI(api_key=api_key, base_url=base_url)

    try:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(_process_single_ocr_item, item, config, engine, shared_client)
                for item in items
            ]
            results = [f.result() for f in futures]
    finally:
        if shared_client is not None:
            shared_client.close()

    results.sort(key=lambda x: x.get("timestamp", 0))
    return results


@router.post("/ocr_courseware")
async def ocr_courseware(request: CoursewareOcrRequest):
    """课件 OCR 批处理 HTTP 接口。"""
    items = request.items or []
    if not items:
        return {"results": []}
    if len(items) > MAX_OCR_ITEMS_PER_REQUEST:
        raise HTTPException(status_code=400, detail=f"单次最多支持 {MAX_OCR_ITEMS_PER_REQUEST} 张图片 OCR")

    try:
        config = await asyncio.to_thread(build_config_model, request.config, require_llm_key=False)
        results = await asyncio.to_thread(_run_ocr_batch, items, config)

        video_md5 = (request.video_md5 or "").strip().lower()
        if video_md5 and len(video_md5) == 32:
            try:
                from .mysql_store import append_artifact_event_by_md5

                await asyncio.to_thread(
                    append_artifact_event_by_md5,
                    video_md5,
                    artifact_type="courseware_ocr",
                    content_json={"items": results},
                    artifact_meta={"config": sanitize_config(config.model_dump())},
                )
            except Exception as exc:
                logger.warning("保存课件 OCR 结果到 MySQL 失败: %s", exc)

        return {"results": results}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("课件 OCR 批处理失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
