"""
音视频与文档处理的公共工具模块。

职责：
1. 统一文件 MD5 流式计算（消除 analyze/capture/file_routes/task_worker 四份重复实现）；
2. 统一文档正文抽取（严格区分真实解析失败与空文本，拒绝将异常信息误送 LLM）；
3. 统一标题清洗、Markdown 标签提取、字幕语言检测；
4. 统一校验 Whisper 模型名称白名单，阻断任意路径/仓库注入。
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Iterable

from .security import ALLOWED_DOCUMENT_EXTS, LEGACY_BINARY_OFFICE_EXTS

# 允许的 Faster-Whisper 官方标准模型白名单
ALLOWED_WHISPER_MODELS = frozenset(
    {
        "tiny",
        "tiny.en",
        "base",
        "base.en",
        "small",
        "small.en",
        "medium",
        "medium.en",
        "large-v1",
        "large-v2",
        "large-v3",
        "large",
        "distil-large-v2",
        "distil-large-v3",
        "distil-medium.en",
        "distil-small.en",
        "turbo",
        "large-v3-turbo",
    }
)


def file_md5(path: str) -> str:
    """
    分块计算本地文件的 MD5 十六进制摘要，避免大文件一次性加载入内存。
    """
    hasher = hashlib.md5()
    with open(path, "rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def extract_document_text(file_path: str, ext: str) -> str:
    """
    从受支持的文档中提取纯文本内容。

    说明：
    - 支持 .pdf / .docx / .pptx / .txt / .md；
    - 遇到旧版二进制 .doc / .ppt 或文件损坏时显式抛出 ValueError，
      绝不将 "Error extracting text: ..." 字符串伪装成正文送给 LLM。
    """
    normalized_ext = (ext or "").strip().lower()
    if normalized_ext in LEGACY_BINARY_OFFICE_EXTS:
        raise ValueError(f"暂不支持旧版二进制格式 {normalized_ext}，请先另存为 .docx 或 .pptx 后再分析")
    if normalized_ext not in ALLOWED_DOCUMENT_EXTS:
        raise ValueError(f"不支持的文档格式: {normalized_ext or 'unknown'}")

    parts: list[str] = []
    try:
        if normalized_ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(file_path)
            for page in reader.pages:
                extracted = page.extract_text()
                if extracted:
                    parts.append(extracted)
        elif normalized_ext == ".docx":
            from docx import Document

            doc = Document(file_path)
            for para in doc.paragraphs:
                if para.text:
                    parts.append(para.text)
            for table in doc.tables:
                for row in table.rows:
                    row_cells = [cell.text.strip() for cell in row.cells if cell.text and cell.text.strip()]
                    if row_cells:
                        parts.append(" | ".join(row_cells))
        elif normalized_ext == ".pptx":
            from pptx import Presentation

            prs = Presentation(file_path)
            for slide in prs.slides:
                for shape in slide.shapes:
                    if hasattr(shape, "text") and shape.text:
                        parts.append(shape.text)
        elif normalized_ext in (".txt", ".md"):
            with open(file_path, "r", encoding="utf-8", errors="ignore") as file_obj:
                parts.append(file_obj.read())
    except Exception as exc:
        raise ValueError(f"文档正文解析失败 ({normalized_ext}): {exc}") from exc

    return "\n".join(parts).strip()


def sanitize_display_title(raw_title: str) -> str:
    """
    清理 Markdown 标题前缀、首尾引号与多余空白，返回规范展示标题。
    """
    cleaned = (raw_title or "").strip()
    cleaned = re.sub(r"^[#*\s]+", "", cleaned).strip()
    cleaned = cleaned.strip('"').strip("'").strip("“”《》【】").strip()
    return cleaned


def looks_like_bv_id(text: str) -> bool:
    """
    判断字符串是否仅为 B 站 BV 号或空文本，用于过滤低质量默认标题。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    return bool(re.fullmatch(r"BV[0-9A-Za-z]{10}", cleaned, flags=re.IGNORECASE))


def extract_tags_from_markdown(markdown_text: str, max_tags: int = 5) -> list[str]:
    """
    从分析报告末尾的 `## 标签 / ## Tags / ## 关键词` 段落提取去重标签列表。
    """
    if not markdown_text:
        return []
    match = re.search(
        r"(?mi)^#{1,3}\s*(?:Tags|标签|关键词|Keywords)\s*[:：]?\s*\n(.*?)(?:\n#{1,3}\s+|\Z)",
        markdown_text,
        flags=re.DOTALL,
    )
    if not match:
        return []

    block = (match.group(1) or "").strip()
    if not block:
        return []

    raw_items: list[str] = []
    for line in block.splitlines():
        line_clean = re.sub(r"^\s*[-*•\d.]+\s*", "", line).strip()
        if not line_clean:
            continue
        raw_items.extend(re.split(r"[,，、;；|/\s]+", line_clean))

    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        tag = item.strip().lstrip("#").strip("`*_\"'()（）[]【】")
        if not tag or len(tag) > 32:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(tag)
        if len(result) >= max_tags:
            break
    return result


def detect_subtitle_source_lang(lines: Iterable) -> str:
    """
    统计前 200 条字幕中的中英文字符占比，返回源语言编码（'zh' 或 'en'）。
    """
    cjk_count = 0
    latin_count = 0
    for idx, line in enumerate(lines or []):
        if idx >= 200:
            break
        text = getattr(line, "text", None)
        if text is None and isinstance(line, dict):
            text = line.get("text", "")
        text_str = str(text or "")
        cjk_count += len(re.findall(r"[\u4e00-\u9fff]", text_str))
        latin_count += len(re.findall(r"[A-Za-z]", text_str))
    return "zh" if cjk_count >= latin_count else "en"


def validate_whisper_model_size(model_size: str | None) -> str:
    """
    校验 Whisper 模型规格，防止通过配置注入任意 HuggingFace 仓库或敏感本地路径。
    允许白名单模型名，或项目内置的 <cwd>/model/whisper 预下载目录。
    """
    candidate = (model_size or "").strip() or "medium"
    if candidate in ALLOWED_WHISPER_MODELS:
        return candidate

    # 允许指向项目根目录下的预下载 model/whisper 目录
    allowed_local_dir = os.path.realpath(os.path.join(os.getcwd(), "model", "whisper"))
    resolved_candidate = os.path.realpath(candidate)
    if resolved_candidate == allowed_local_dir and os.path.isdir(allowed_local_dir):
        return allowed_local_dir

    raise ValueError(
        f"不支持的 Whisper 模型规格: {candidate}，允许值: {', '.join(sorted(ALLOWED_WHISPER_MODELS))}"
    )
