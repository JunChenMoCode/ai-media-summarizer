"""
本地 Transformers 字幕翻译模块。

改进要点：
1. 懒加载 torch 与 transformers，避免后端启动阶段无条件加载重型 ML 库拖慢启动速度；
2. 为全局模型缓存 _TRANSLATORS 增加互斥锁，避免并发请求重复加载导致显存/内存 OOM；
3. 复用 media_utils.detect_subtitle_source_lang 统一语言判定逻辑。
"""

from __future__ import annotations

import os
import threading

from .media_utils import detect_subtitle_source_lang
from .models import TranscriptLine

_TRANSLATOR_LOCK = threading.Lock()
_TRANSLATORS: dict[str, tuple] = {}


def get_translator(device_pref: str | None, model_name: str):
    """
    线程安全地获取或懒加载翻译模型缓存。
    """
    import torch
    from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

    use_cuda = (device_pref or "").strip().lower() == "cuda" and torch.cuda.is_available()
    device = "cuda" if use_cuda else "cpu"
    key = f"{model_name}:{device}"

    if key in _TRANSLATORS:
        return _TRANSLATORS[key]

    with _TRANSLATOR_LOCK:
        if key in _TRANSLATORS:
            return _TRANSLATORS[key]
        tokenizer = AutoTokenizer.from_pretrained(model_name)
        model = AutoModelForSeq2SeqLM.from_pretrained(model_name)
        model.to(device)
        model.eval()
        _TRANSLATORS[key] = (tokenizer, model, device)
        return _TRANSLATORS[key]


def translate_lines(lines: list[TranscriptLine], device_pref: str | None) -> list[str]:
    """
    按批次执行字幕双向翻译（中 <-> 英）。
    """
    import torch

    source_lang = detect_subtitle_source_lang(lines)
    if source_lang == "en":
        model_name = os.getenv("TRANSLATE_MODEL_EN_ZH", "Helsinki-NLP/opus-mt-en-zh")
    else:
        model_name = os.getenv(
            "TRANSLATE_MODEL_ZH_EN",
            os.getenv("TRANSLATE_MODEL", "Helsinki-NLP/opus-mt-zh-en"),
        )

    tokenizer, model, device = get_translator(device_pref, model_name)
    texts = [line.text for line in lines]
    batch_size = max(1, int(os.getenv("TRANSLATE_BATCH_SIZE", "16")))
    results: list[str] = []

    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        inputs = tokenizer(batch, return_tensors="pt", padding=True, truncation=True)
        inputs = {k: v.to(device) for k, v in inputs.items()}
        with torch.no_grad():
            outputs = model.generate(**inputs, max_new_tokens=256)
        decoded = tokenizer.batch_decode(outputs, skip_special_tokens=True)
        results.extend(decoded)

    return results
