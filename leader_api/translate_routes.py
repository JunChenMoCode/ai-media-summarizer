"""
字幕翻译 HTTP 路由模块。
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException

from .config_service import build_config_model
from .media_utils import detect_subtitle_source_lang
from .models import TranslateRequest
from .translate import translate_lines

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/translate")
async def translate_subtitles(request: TranslateRequest):
    """
    批量翻译字幕行，并将结果丢到线程池执行以不阻塞事件循环。
    """
    lines = request.lines or []
    if not lines:
        return {"translations": []}

    try:
        config = await asyncio.to_thread(build_config_model, request.config, require_llm_key=False)
        source_lang = detect_subtitle_source_lang(lines)
        target_lang = "en" if source_lang == "zh" else "zh"

        translated_texts = await asyncio.to_thread(translate_lines, lines, config.device)
        translations = [{"index": i, "text": text} for i, text in enumerate(translated_texts)]

        if request.video_md5:
            try:
                from .mysql_store import save_artifact_by_md5

                translated_lines = [
                    {
                        "timestamp": float(getattr(line, "timestamp", 0.0) or 0.0),
                        "text": translations[i]["text"],
                    }
                    for i, line in enumerate(lines)
                ]
                await asyncio.to_thread(
                    save_artifact_by_md5,
                    request.video_md5,
                    artifact_type=f"subtitle_translation_{target_lang}",
                    artifact_version=1,
                    content_json={
                        "source_lang": source_lang,
                        "target_lang": target_lang,
                        "lines": translated_lines,
                    },
                )
            except Exception as exc:
                logger.warning("保存字幕翻译结果到 MySQL 失败: %s", exc)

        return {"translations": translations}
    except Exception as exc:
        logger.exception("字幕翻译失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
