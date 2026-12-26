"""
LLM 聊天（WebSocket）、思维导图与课程笔记路由模块。

改进要点：
1. 统一通过 async with AsyncOpenAI(...) 管理连接生命周期，杜绝 httpx 连接池泄漏；
2. 正确捕获 WebSocketDisconnect，避免断开后再次 send_json/close 引发二次异常；
3. 支持可选 API_AUTH_TOKEN 对 WebSocket 握手进行鉴权；
4. 增强思维导图 JSON 提取逻辑，清理死代码并将同步 MySQL 写入移入线程池。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from openai import AsyncOpenAI, BadRequestError

from .config_service import build_config_model, sanitize_config
from .models import MindMapRequest, NotesRequest
from .security import get_api_auth_token, verify_api_token_value

router = APIRouter()
logger = logging.getLogger(__name__)

_FALLBACK_MODELS = [
    "deepseek-ai/DeepSeek-V2.5",
    "Qwen/Qwen2.5-7B-Instruct",
    "deepseek-ai/DeepSeek-V3",
]


def _extract_ws_token(websocket: WebSocket) -> str:
    """从 WebSocket 查询参数或请求头中提取可选鉴权令牌。"""
    query_token = (websocket.query_params.get("token") or "").strip()
    if query_token:
        return query_token
    auth_header = (websocket.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return (websocket.headers.get("x-api-token") or "").strip()


def _extract_think_blocks(text: str) -> tuple[str, str]:
    """拆分模型输出中的 <think>...</think> 推理块与正文内容。"""
    if not text:
        return "", ""
    s = str(text)
    think_parts: list[str] = []
    out_parts: list[str] = []
    idx = 0
    while idx < len(s):
        start = s.find("<think>", idx)
        if start < 0:
            out_parts.append(s[idx:])
            break
        out_parts.append(s[idx:start])
        end = s.find("</think>", start + len("<think>"))
        if end < 0:
            out_parts.append(s[start:])
            break
        think_parts.append(s[start + len("<think>") : end])
        idx = end + len("</think>")
    return "".join(out_parts), "".join(think_parts)


def _extract_json_payload(raw_text: str) -> dict:
    """从 LLM 文本输出中稳健解析 JSON 对象（兼容代码围栏与前后说明文字）。"""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _persist_chat_session(
    *,
    video_md5: str,
    used_model: str,
    messages: list,
    assistant_content: str,
    assistant_reasoning: str,
    transcript: str,
    summary: str,
    config_dict: dict,
) -> None:
    """将完整的单轮对话持久化至 MySQL chat_session 事件记录。"""
    from .mysql_store import append_artifact_event_by_md5

    clean_content, think_from_content = _extract_think_blocks(assistant_content)
    merged_reasoning = assistant_reasoning or ""
    if think_from_content.strip():
        merged_reasoning = (
            f"{merged_reasoning}\n{think_from_content}".strip()
            if merged_reasoning
            else think_from_content.strip()
        )

    normalized_messages = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = (msg.get("role") or "").strip()
        if not role:
            continue
        normalized = {"role": role, "content": msg.get("content", "")}
        if msg.get("kind") is not None:
            normalized["kind"] = msg.get("kind")
        normalized_messages.append(normalized)

    if merged_reasoning:
        normalized_messages.append(
            {
                "role": "assistant",
                "kind": "reasoning",
                "content": merged_reasoning,
                "reasoningExpanded": False,
            }
        )
    normalized_messages.append({"role": "assistant", "kind": "content", "content": clean_content})

    append_artifact_event_by_md5(
        video_md5,
        artifact_type="chat_session",
        content_json={
            "model": used_model,
            "messages": normalized_messages,
            "assistant": {"content": clean_content, "reasoning": merged_reasoning},
            "context": {"transcript": transcript, "summary": summary},
        },
        artifact_meta={"config": sanitize_config(config_dict)},
    )


async def _create_stream_with_fallback(client: AsyncOpenAI, primary_model: str, chat_messages: list[dict]):
    """调用流式对话接口，遇到模型不存在错误时自动尝试回退列表。"""
    try:
        stream = await client.chat.completions.create(model=primary_model, messages=chat_messages, stream=True)
        return stream, primary_model
    except Exception as exc:
        err_str = str(exc)
        if "Model does not exist" not in err_str and "400" not in err_str:
            raise
        logger.warning("聊天模型 %s 不可用，尝试回退模型", primary_model)
        for fallback in _FALLBACK_MODELS:
            if fallback == primary_model:
                continue
            try:
                stream = await client.chat.completions.create(model=fallback, messages=chat_messages, stream=True)
                return stream, fallback
            except Exception as inner_exc:
                logger.warning("回退聊天模型 %s 失败: %s", fallback, inner_exc)
        raise


@router.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket):
    """前端聊天面板流式 WebSocket 接口。"""
    if get_api_auth_token() and not verify_api_token_value(_extract_ws_token(websocket)):
        await websocket.close(code=1008, reason="Unauthorized")
        return

    await websocket.accept()
    video_md5 = ""
    transcript = ""
    summary = ""
    messages: list = []
    used_model = ""
    assistant_reasoning = ""
    assistant_content = ""
    config_dict: dict = {}
    client_disconnected = False

    try:
        data = await websocket.receive_json()
        if "messages" in data and isinstance(data["messages"], list):
            messages = data["messages"]
            transcript = data.get("transcript", "") or ""
            summary = data.get("summary", "") or ""
        else:
            messages = [{"role": "user", "content": "Hello"}]

        video_md5 = (data.get("video_md5", "") or "").strip().lower()
        req_cfg = data.get("config") if isinstance(data.get("config"), dict) else None
        config = await asyncio.to_thread(build_config_model, req_cfg, require_llm_key=True)
        config_dict = config.model_dump()

        system_prompt = (
            "你是一个专业的视频内容助手。你可以根据视频的字幕内容和摘要回答用户的问题。\n"
            f"视频摘要：{summary}\n"
            f"视频字幕片段：{transcript[:5000]}...\n"
            "请以Markdown格式回答。如果需要进行详细解释，请使用 <think>...</think> 包裹思考过程。"
        )
        chat_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role"):
                chat_messages.append({"role": msg["role"], "content": msg.get("content", "")})

        async with AsyncOpenAI(api_key=config.openai_api_key, base_url=config.openai_base_url) as client:
            response, used_model = await _create_stream_with_fallback(client, config.llm_model, chat_messages)
            async for chunk in response:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning:
                    assistant_reasoning += reasoning
                    await websocket.send_json({"type": "reasoning", "delta": reasoning})
                if delta.content:
                    assistant_content += delta.content
                    await websocket.send_json({"type": "content", "delta": delta.content})
    except WebSocketDisconnect:
        client_disconnected = True
        logger.info("WebSocket 聊天连接已由客户端主动断开")
    except Exception as exc:
        logger.warning("WebSocket 聊天执行异常: %s", exc)
        if not client_disconnected:
            try:
                await websocket.send_json({"type": "error", "content": str(exc)})
            except Exception:
                client_disconnected = True
    finally:
        if video_md5 and len(video_md5) == 32 and assistant_content:
            try:
                await asyncio.to_thread(
                    _persist_chat_session,
                    video_md5=video_md5,
                    used_model=used_model,
                    messages=messages,
                    assistant_content=assistant_content,
                    assistant_reasoning=assistant_reasoning,
                    transcript=transcript,
                    summary=summary,
                    config_dict=config_dict,
                )
            except Exception as exc:
                logger.warning("保存聊天记录失败: %s", exc)
        if not client_disconnected:
            try:
                await websocket.close()
            except Exception:
                pass


@router.post("/generate_mindmap")
async def generate_mindmap(request: MindMapRequest):
    """根据字幕内容生成 G6 TreeGraph 结构的思维导图 JSON。"""
    system_prompt = """
你是一个思维导图专家。请根据用户提供的视频字幕内容，生成一个结构化的思维导图数据。
返回格式必须是符合 G6 TreeGraph 的 JSON 数据结构。

结构示例：
{
  "id": "root",
  "label": "🎥 核心主题",
  "children": [
    {
      "id": "c1",
      "label": "🌟 分支1",
      "children": [
        {"id": "c1-1", "label": "💡 子节点1"}
      ]
    }
  ]
}

要求：
1. 根节点应该是视频的主题。
2. 第一层子节点是主要章节或关键话题。
3. 后续子节点是详细知识点。
4. 确保 id 唯一。
5. 只返回 JSON，不要包含 Markdown 格式标记 (如 ```json)。
6. 请在每个节点的 label 中适当增加 Emoji 表情符号进行修饰，使思维导图更加生动直观。
"""
    try:
        config = await asyncio.to_thread(build_config_model, request.config, require_llm_key=True)
        async with AsyncOpenAI(api_key=config.openai_api_key, base_url=config.openai_base_url) as client:
            response = await client.chat.completions.create(
                model=config.llm_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"视频字幕内容如下：\n{request.transcript[:20000]}"},
                ],
            )

        content = response.choices[0].message.content or ""
        result = _extract_json_payload(content)

        if request.video_md5:
            try:
                from .mysql_store import save_artifact_by_md5

                await asyncio.to_thread(
                    save_artifact_by_md5,
                    request.video_md5,
                    artifact_type="mindmap_g6",
                    artifact_version=1,
                    content_json=result,
                    artifact_meta={"config": sanitize_config(config.model_dump())},
                )
            except Exception as exc:
                logger.warning("保存思维导图到 MySQL 失败: %s", exc)
        return result
    except Exception as exc:
        logger.exception("生成思维导图失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/generate_notes")
async def generate_notes(request: NotesRequest):
    """根据字幕内容生成结构化 Markdown 课程笔记。"""
    system_prompt = """你是一个专业的课程笔记整理助手。请根据提供的视频字幕内容，整理出一份结构清晰、重点突出的Markdown格式笔记。

要求：
1. 使用一级标题、二级标题等Markdown语法组织内容。
2. 提取关键概念和定义，并用加粗显示。
3. 总结每个章节的核心要点。
4. 如果有列表内容，请使用无序或有序列表。
5. 保持语言简洁流畅，适合复习和查阅。
6. 不要包含“视频”、“字幕”等词汇，直接呈现知识内容。
"""
    try:
        config = await asyncio.to_thread(build_config_model, request.config, require_llm_key=True)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"视频字幕内容如下：\n{request.transcript[:25000]}"},
        ]

        async with AsyncOpenAI(api_key=config.openai_api_key, base_url=config.openai_base_url) as client:
            try:
                response = await client.chat.completions.create(model=config.llm_model, messages=messages)
            except BadRequestError as exc:
                is_model_error = "Model does not exist" in str(exc) or (
                    isinstance(exc.body, dict) and exc.body.get("code") == 20012
                )
                if not is_model_error:
                    raise
                logger.warning("笔记模型 %s 不可用，尝试回退列表", config.llm_model)
                response = None
                for fallback in _FALLBACK_MODELS:
                    if fallback == config.llm_model:
                        continue
                    try:
                        response = await client.chat.completions.create(model=fallback, messages=messages)
                        break
                    except Exception as inner_exc:
                        logger.warning("回退笔记模型 %s 失败: %s", fallback, inner_exc)
                if response is None:
                    raise

        notes_text = response.choices[0].message.content or ""
        if request.video_md5:
            try:
                from .mysql_store import save_artifact_by_md5

                await asyncio.to_thread(
                    save_artifact_by_md5,
                    request.video_md5,
                    artifact_type="course_notes",
                    artifact_version=1,
                    content_text=notes_text,
                    artifact_meta={"config": sanitize_config(config.model_dump())},
                )
            except Exception as exc:
                logger.warning("保存课程笔记到 MySQL 失败: %s", exc)
        return {"notes": notes_text}
    except Exception as exc:
        logger.exception("生成课程笔记失败: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
