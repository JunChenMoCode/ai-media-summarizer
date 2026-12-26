"""
统一配置加载、合并与脱敏服务。

职责：
1. 集中管理全局配置默认值，消除 8+ 处路由重复构造 ConfigModel 且默认值漂移的问题；
2. 兼容 MySQL 启用/禁用两种模式（MySQL 未启用时自动回退到请求配置与环境变量，不再直接崩溃）；
3. 提供安全的数值解析，避免空字符串、"null" 或 None 引发 float()/int() 崩溃；
4. 提供统一的密钥脱敏方法，确保日志与持久化 meta_json 绝不泄露明文 API Key。
"""

from __future__ import annotations

import os
from typing import Any

from .models import ConfigModel

# 需要脱敏的敏感配置键名（统一按小写匹配）
_SENSITIVE_KEY_TOKENS = ("api_key", "secret", "password", "token")
# 视为无效空值的字符串占位符（防止前端 localStorage 写入 "null"/"undefined" 后污染后端）
_EMPTY_SENTINELS = {"", "null", "none", "undefined", "nan"}


def _clean_optional_str(value: Any) -> str:
    """
    将配置值规整为干净字符串，过滤 None 及 "null"/"undefined" 等脏占位值。
    """
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in _EMPTY_SENTINELS:
        return ""
    return text


def safe_float(value: Any, default: float) -> float:
    """
    安全解析浮点配置项，遇到 None、空串、非法字符串时回退默认值。
    """
    cleaned = _clean_optional_str(value)
    if not cleaned:
        return default
    try:
        return float(cleaned)
    except (TypeError, ValueError):
        return default


def safe_int(value: Any, default: int) -> int:
    """
    安全解析整数配置项，遇到 None、空串、非法字符串时回退默认值。
    """
    cleaned = _clean_optional_str(value)
    if not cleaned:
        return default
    try:
        return int(cleaned)
    except (TypeError, ValueError):
        return default


def sanitize_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """
    对配置字典进行深拷贝脱敏，移除所有明文密钥字段，用于安全写库与日志打印。
    """
    if not isinstance(config, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in config.items():
        lower_key = str(key).lower()
        if any(token in lower_key for token in _SENSITIVE_KEY_TOKENS):
            continue
        clean[key] = value
    return clean


def mask_secret_preview(secret: str | None) -> str:
    """
    将密钥转换为安全的日志掩码字符串（不泄露明文）。
    """
    cleaned = _clean_optional_str(secret)
    if not cleaned:
        return "EMPTY"
    if len(cleaned) <= 8:
        return "***"
    return f"{cleaned[:4]}...{cleaned[-4:]}"


def _env_defaults() -> dict[str, Any]:
    """
    读取环境变量与全局兜底默认配置。
    """
    default_device = _clean_optional_str(os.getenv("DEVICE")) or "cuda"
    default_compute = _clean_optional_str(os.getenv("COMPUTE_TYPE")) or (
        "int8_float16" if default_device == "cuda" else "int8"
    )
    return {
        "openai_api_key": _clean_optional_str(os.getenv("OPENAI_API_KEY")),
        "openai_base_url": _clean_optional_str(os.getenv("OPENAI_BASE_URL")) or "https://api.siliconflow.cn/v1",
        "llm_model": _clean_optional_str(os.getenv("LLM_MODEL")) or "deepseek-ai/DeepSeek-V3",
        "ocr_engine": _clean_optional_str(os.getenv("OCR_ENGINE")) or "vl",
        "vl_model": _clean_optional_str(os.getenv("VL_MODEL")) or "Pro/Qwen/Qwen2-VL-7B-Instruct",
        "vl_base_url": _clean_optional_str(os.getenv("VL_BASE_URL")) or "https://api.siliconflow.cn/v1",
        "vl_api_key": _clean_optional_str(os.getenv("VL_API_KEY")),
        "model_size": _clean_optional_str(os.getenv("MODEL_SIZE")) or "medium",
        "device": default_device,
        "compute_type": default_compute,
        "capture_offset": safe_float(os.getenv("CAPTURE_OFFSET"), 5.0),
    }


def _load_db_config_safe() -> dict[str, Any]:
    """
    安全读取 MySQL 中保存的全局配置；当 MySQL 未启用或读取失败时返回空字典而非抛错。
    """
    try:
        from .mysql_store import load_app_config, mysql_enabled

        if not mysql_enabled():
            return {}
        cfg = load_app_config()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _merge_non_empty(target: dict[str, Any], source: dict[str, Any] | None) -> None:
    """
    仅将 source 中非空、非脏占位符的字段合并覆盖到 target。
    """
    if not isinstance(source, dict):
        return
    for key, value in source.items():
        if value is None:
            continue
        if isinstance(value, str) and not _clean_optional_str(value):
            continue
        target[key] = value


def load_effective_config_dict(
    override: dict[str, Any] | ConfigModel | None = None,
    *,
    require_llm_key: bool = False,
) -> dict[str, Any]:
    """
    按优先级合并最终生效配置字典：
    默认值 / 环境变量 < 数据库 app_config < 请求/任务级 override。

    参数：
    - override: 路由入参或任务级覆盖配置（支持 dict 或 ConfigModel）
    - require_llm_key: 为 True 且合并后仍缺少 openai_api_key 时抛出清晰错误
    """
    merged = _env_defaults()

    db_cfg = _load_db_config_safe()
    _merge_non_empty(merged, db_cfg)

    override_dict: dict[str, Any] | None = None
    if isinstance(override, ConfigModel):
        override_dict = override.model_dump()
    elif isinstance(override, dict):
        override_dict = override
    _merge_non_empty(merged, override_dict)

    # 统一规范关键类型字段，防止 "null" 或空串向下游泄漏
    merged["openai_api_key"] = _clean_optional_str(merged.get("openai_api_key"))
    merged["openai_base_url"] = _clean_optional_str(merged.get("openai_base_url")) or "https://api.siliconflow.cn/v1"
    merged["llm_model"] = _clean_optional_str(merged.get("llm_model")) or "deepseek-ai/DeepSeek-V3"
    merged["ocr_engine"] = _clean_optional_str(merged.get("ocr_engine")) or "vl"
    merged["vl_model"] = _clean_optional_str(merged.get("vl_model")) or "Pro/Qwen/Qwen2-VL-7B-Instruct"
    merged["vl_base_url"] = _clean_optional_str(merged.get("vl_base_url")) or merged["openai_base_url"]
    merged["vl_api_key"] = _clean_optional_str(merged.get("vl_api_key"))
    merged["model_size"] = _clean_optional_str(merged.get("model_size")) or "medium"
    merged["device"] = _clean_optional_str(merged.get("device")) or "cuda"
    merged["compute_type"] = _clean_optional_str(merged.get("compute_type")) or (
        "int8_float16" if merged["device"] == "cuda" else "int8"
    )
    merged["capture_offset"] = safe_float(merged.get("capture_offset"), 5.0)

    if require_llm_key and not merged["openai_api_key"]:
        raise RuntimeError("未配置有效的 LLM API Key，请先在前端设置页保存或在 .env 中配置 OPENAI_API_KEY")

    return merged


def build_config_model(
    override: dict[str, Any] | ConfigModel | None = None,
    *,
    require_llm_key: bool = False,
) -> ConfigModel:
    """
    构建标准化 ConfigModel 实例，供各业务路由直接复用。
    """
    cfg = load_effective_config_dict(override=override, require_llm_key=require_llm_key)
    return ConfigModel(
        openai_api_key=cfg["openai_api_key"],
        openai_base_url=cfg["openai_base_url"],
        llm_model=cfg["llm_model"],
        ocr_engine=cfg["ocr_engine"],
        vl_model=cfg["vl_model"],
        vl_base_url=cfg["vl_base_url"],
        vl_api_key=cfg["vl_api_key"],
        model_size=cfg["model_size"],
        device=cfg["device"],
        compute_type=cfg["compute_type"],
        capture_offset=cfg["capture_offset"],
    )
