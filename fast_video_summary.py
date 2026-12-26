"""
音视频极速分析引擎（音频直提 + Faster-Whisper ASR + LLM 结构化分段 + 并行最佳帧截图）。

改进要点：
1. 全局 Whisper 模型缓存加线程锁 + 白名单校验，杜绝并发加载 OOM 与任意模型路径注入；
2. HF_ENDPOINT 改用 setdefault，尊重用户自定义环境变量；
3. 当外部已传入完整 config 时不再重复查询数据库；
4. 修复 capture_frame 的 fps==0 除零与 total_frames==0 越界 Bug；
5. 修复 _ffmpeg_grab 硬编码 "ffmpeg"、无 timeout 与命令行参数注入隐患；
6. 修复 parallel_screenshots 忽略截图失败导致写入 404 坏图路径的问题；
7. 修复 _repair_json_text 误替换合法 JSON 字符串内中文引号的问题；
8. run() 使用 finally 确保临时音频文件与 OpenAI 客户端连接池在任何退出路径均被释放。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
import ffmpeg
from dotenv import load_dotenv
from faster_whisper import WhisperModel
from openai import OpenAI

# 自动探测 imageio-ffmpeg 内置二进制路径
_FFMPEG_BIN = "ffmpeg"
try:
    import imageio_ffmpeg

    _FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()
    os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + os.path.dirname(_FFMPEG_BIN)
except ImportError:
    pass

load_dotenv()

# 仅在用户未显式配置 HF_ENDPOINT 时提供国内镜像默认值
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

VIDEO_PATH = os.getenv("VIDEO_PATH", "input.mp4")
OUTPUT_DIR = os.getenv("OUTPUT_DIR", "output")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.siliconflow.cn/v1")

MODEL_SIZE = os.getenv("MODEL_SIZE", "medium")
DEVICE = os.getenv("DEVICE", "cuda")
DEFAULT_COMPUTE_TYPE = "int8_float16" if DEVICE == "cuda" else "int8"
COMPUTE_TYPE = os.getenv("COMPUTE_TYPE", DEFAULT_COMPUTE_TYPE)
LLM_MODEL = os.getenv("LLM_MODEL", "zai-org/GLM-4.6")
CAPTURE_OFFSET = float(os.getenv("CAPTURE_OFFSET", "5.0"))

# 线程安全的全局 Whisper 模型缓存
_MODEL_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, WhisperModel] = {}

_ALLOWED_WHISPER_MODELS = frozenset(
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


def _strip_code_fences(text: str) -> str:
    """去除 LLM 输出首尾的 Markdown 代码块围栏。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def _extract_json_object(text: str) -> str:
    """截取最外层花括号包裹的 JSON 文本片段。"""
    if not text:
        return ""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return ""
    return text[start : end + 1]


def _escape_newlines_in_strings(text: str) -> str:
    """将 JSON 字符串字面量内未转义的换行符/制表符转为合法转义序列。"""
    if not text:
        return ""
    out: list[str] = []
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                out.append(ch)
                esc = False
                continue
            if ch == "\\":
                out.append(ch)
                esc = True
                continue
            if ch == '"':
                in_str = False
                out.append(ch)
                continue
            if ch in ("\n", "\r"):
                out.append("\\n")
                continue
            if ch == "\t":
                out.append("\\t")
                continue
            out.append(ch)
        else:
            if ch == '"':
                in_str = True
            out.append(ch)
    return "".join(out)


def _repair_json_structure(text: str) -> str:
    """仅修复尾随逗号、控制字符与字符串内未转义换行，不盲目破坏中文双引号。"""
    t = (text or "").strip().replace("\ufeff", "")
    if not t:
        return t
    t = _escape_newlines_in_strings(t)
    t = re.sub(r",\s*([}\]])", r"\1", t)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t)
    return t.strip()


def _repair_json_with_quotes(text: str) -> str:
    """兜底修复：仅当结构修复仍无法解析时，再尝试将全角弯引号替换为半角引号。"""
    t = _repair_json_structure(text)
    if not t:
        return t
    return t.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")


def _parse_json_best_effort(text: str):
    """按安全优先级依次尝试解析 LLM 返回的 JSON 内容。"""
    base = _strip_code_fences(text)
    extracted = _extract_json_object(base)
    candidates = [
        base,
        extracted,
        _escape_newlines_in_strings(base),
        _escape_newlines_in_strings(extracted),
        _repair_json_structure(base),
        _repair_json_structure(extracted),
        _repair_json_with_quotes(base),
        _repair_json_with_quotes(extracted),
    ]

    parse_error = None
    seen: set[str] = set()
    for candidate in candidates:
        c = (candidate or "").strip()
        if not c or c in seen:
            continue
        seen.add(c)
        try:
            return json.loads(c)
        except Exception as exc:
            parse_error = exc
    raise parse_error or ValueError("empty json content")


def _validate_whisper_model(model_size: str) -> str:
    """校验 Whisper 模型名称白名单或本地预下载目录，防止任意路径/仓库注入。"""
    candidate = (model_size or "").strip() or "medium"
    if candidate in _ALLOWED_WHISPER_MODELS:
        return candidate
    allowed_local_dir = os.path.realpath(os.path.join(os.getcwd(), "model", "whisper"))
    if os.path.realpath(candidate) == allowed_local_dir and os.path.isdir(allowed_local_dir):
        return allowed_local_dir
    raise ValueError(f"不支持的 Whisper 模型规格: {candidate}")


class FastVideoAnalyzer:
    """视频快速转录、LLM 结构化总结与关键帧提取执行器。"""

    def __init__(self, video_path, output_dir, config=None, progress_callback=None, selected_images=None):
        self.video_path = str(video_path or "")
        self.output_dir = output_dir
        self.progress_callback = progress_callback
        self.selected_images = selected_images or []

        # 仅在未传入 config 时回退查询数据库，避免路由层与引擎层重复查库
        db_config: dict = {}
        if not config:
            try:
                from leader_api.mysql_store import load_app_config, mysql_enabled

                if mysql_enabled():
                    db_config = load_app_config() or {}
            except Exception as exc:
                print(f">>> [Warning] Load DB config failed: {exc}")

        def _get_conf(key: str, env_key: str, default):
            if config and config.get(key) is not None and str(config.get(key)).strip().lower() not in ("", "null", "none", "undefined"):
                return config[key]
            if db_config.get(key) is not None and str(db_config.get(key)).strip().lower() not in ("", "null", "none", "undefined"):
                return db_config[key]
            val = os.getenv(env_key)
            if val is not None and val.strip():
                return val
            return default

        raw_offset = _get_conf("capture_offset", "CAPTURE_OFFSET", CAPTURE_OFFSET)
        try:
            capture_offset = float(raw_offset)
        except (TypeError, ValueError):
            capture_offset = 5.0

        self.config = {
            "openai_api_key": _get_conf("openai_api_key", "OPENAI_API_KEY", OPENAI_API_KEY),
            "openai_base_url": _get_conf("openai_base_url", "OPENAI_BASE_URL", OPENAI_BASE_URL),
            "llm_model": _get_conf("llm_model", "LLM_MODEL", LLM_MODEL),
            "model_size": _get_conf("model_size", "MODEL_SIZE", MODEL_SIZE),
            "device": _get_conf("device", "DEVICE", DEVICE),
            "compute_type": _get_conf("compute_type", "COMPUTE_TYPE", COMPUTE_TYPE),
            "capture_offset": capture_offset,
            "ocr_engine": _get_conf("ocr_engine", "OCR_ENGINE", "vl"),
            "vl_model": _get_conf("vl_model", "VL_MODEL", "Pro/Qwen/Qwen2-VL-7B-Instruct"),
            "vl_base_url": _get_conf("vl_base_url", "VL_BASE_URL", "https://api.siliconflow.cn/v1"),
            "vl_api_key": _get_conf("vl_api_key", "VL_API_KEY", ""),
            "source_title": (config.get("source_title") if isinstance(config, dict) else "") or "",
        }

        local_whisper_path = os.path.join(os.getcwd(), "model", "whisper")
        if self.config["model_size"] == "medium" and os.path.exists(os.path.join(local_whisper_path, "model.bin")):
            self.config["model_size"] = local_whisper_path

        self.client = OpenAI(
            api_key=self.config["openai_api_key"],
            base_url=self.config["openai_base_url"],
        )

        os.makedirs(self.output_dir, exist_ok=True)
        self.img_dir = os.path.join(self.output_dir, "images")
        os.makedirs(self.img_dir, exist_ok=True)

    def close(self) -> None:
        """显式关闭底层 OpenAI HTTP 连接池。"""
        try:
            if self.client is not None:
                self.client.close()
        except Exception:
            pass

    def get_model(self) -> WhisperModel:
        """线程安全地获取或懒加载 Faster-Whisper 模型单例。"""
        safe_model = _validate_whisper_model(self.config["model_size"])
        m_key = f"{safe_model}_{self.config['device']}_{self.config['compute_type']}"
        if m_key in _MODEL_CACHE:
            return _MODEL_CACHE[m_key]

        with _MODEL_LOCK:
            if m_key in _MODEL_CACHE:
                return _MODEL_CACHE[m_key]
            self.log(f">>> 正在初始化 Whisper 模型 ({m_key})...")
            _MODEL_CACHE[m_key] = WhisperModel(
                safe_model,
                device=self.config["device"],
                compute_type=self.config["compute_type"],
            )
            return _MODEL_CACHE[m_key]

    def extract_audio_stream_copy(self) -> str:
        """优先无损拷贝音频流，失败时自动回退至 MP3 转码。"""
        audio_path = os.path.join(self.output_dir, "temp_audio.m4a")
        try:
            (
                ffmpeg.input(self.video_path)
                .output(audio_path, acodec="copy", map="a", loglevel="error", y=None)
                .run(cmd=_FFMPEG_BIN)
            )
            return audio_path
        except Exception as exc:
            print(f"直接流拷贝失败，回退到转码模式: {exc}")
            audio_path = os.path.join(self.output_dir, "temp_audio.mp3")
            (
                ffmpeg.input(self.video_path)
                .output(audio_path, acodec="libmp3lame", q=4, loglevel="error", y=None)
                .run(cmd=_FFMPEG_BIN)
            )
            return audio_path

    def has_video_stream(self) -> bool:
        """探测媒体源是否包含有效视频画面流。"""
        cap = None
        try:
            cap = cv2.VideoCapture(self.video_path)
            if not cap.isOpened():
                return False
            fps = cap.get(cv2.CAP_PROP_FPS)
            frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
            width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
            height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
            if width > 0 and height > 0:
                return True
            return bool(fps and fps > 0.1 and frame_count and frame_count > 0)
        except Exception:
            return False
        finally:
            if cap is not None:
                cap.release()

    def capture_frame(self, timestamp: float, output_subfolder: str = "courseware") -> str | None:
        """截取指定时间戳的视频帧并保存为 JPEG（修复 fps==0 与越界问题）。"""
        cw_dir = os.path.join(self.output_dir, output_subfolder)
        os.makedirs(cw_dir, exist_ok=True)

        cap = cv2.VideoCapture(self.video_path)
        if not cap.isOpened():
            return None

        try:
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            total_frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
            safe_ts = max(0.0, float(timestamp or 0.0))

            if fps > 0.1 and total_frames > 0:
                frame_no = int(safe_ts * fps)
                if frame_no >= total_frames:
                    frame_no = max(0, int(total_frames - 1))
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
            else:
                cap.set(cv2.CAP_PROP_POS_MSEC, safe_ts * 1000.0)

            ret, frame = cap.read()
        finally:
            cap.release()

        if not ret or frame is None:
            return None

        filename = f"manual_{int(safe_ts * 1000)}.jpg"
        filepath = os.path.join(cw_dir, filename)
        if not cv2.imwrite(filepath, frame):
            return None
        return os.path.join(output_subfolder, filename)

    def fast_transcribe(self, audio_path: str) -> str:
        """使用 VAD 过滤与贪婪解码快速完成语音转写。"""
        try:
            model = self.get_model()
        except Exception as exc:
            print(f"模型加载失败，尝试回退 CPU 模式: {exc}")
            self.config["device"] = "cpu"
            self.config["compute_type"] = "int8"
            model = self.get_model()

        segments, _ = model.transcribe(
            audio_path,
            beam_size=1,
            vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=500),
        )

        full_text_list = []
        for segment in segments:
            start = round(segment.start, 2)
            text = segment.text.strip()
            if text:
                full_text_list.append(f"[{start}s] {text}")
        return "\n".join(full_text_list)

    def _describe_images(self) -> str:
        """调用视觉语言模型为选中的课件截图生成补充文本上下文。"""
        if not self.selected_images:
            return ""

        vl_model = self.config.get("vl_model", "Pro/Qwen/Qwen2-VL-7B-Instruct")
        vl_base_url = self.config.get("vl_base_url", "https://api.siliconflow.cn/v1")
        vl_api_key = self.config.get("vl_api_key") or self.config.get("openai_api_key")
        if not vl_api_key:
            return ""

        descriptions: list[str] = []
        with OpenAI(api_key=vl_api_key, base_url=vl_base_url) as client:
            for idx, img_url in enumerate(self.selected_images):
                try:
                    self.log(f"Analyzing image {idx + 1}/{len(self.selected_images)}...")
                    response = client.chat.completions.create(
                        model=vl_model,
                        messages=[
                            {
                                "role": "user",
                                "content": [
                                    {"type": "image_url", "image_url": {"url": img_url}},
                                    {
                                        "type": "text",
                                        "text": "Describe this image in detail, focusing on text and key visual elements related to the presentation/content.",
                                    },
                                ],
                            }
                        ],
                        max_tokens=500,
                    )
                    desc = response.choices[0].message.content or ""
                    if desc:
                        descriptions.append(f"Image {idx + 1} Content: {desc}")
                except Exception as exc:
                    print(f"Failed to describe image {img_url}: {exc}")

        if descriptions:
            return "\n\n[Visual Context from Selected Courseware Images]:\n" + "\n".join(descriptions) + "\n"
        return ""

    def analyze_segments_with_llm(self, transcript: str):
        """调用 LLM 将字幕转化为结构化章节分段、知识表与专业术语 JSON。"""
        image_context = self._describe_images()
        if image_context:
            self.log(">>> 已生成图片上下文，将合并到 Prompt 中...")

        source_title = str(self.config.get("source_title") or "").strip()
        system_prompt = (
            "你是一个专业的教育内容创作者和视频分析专家。我将提供带有时间戳的视频字幕。"
            "请将其转化为一份结构精美、易于学习的“深度学习笔记”。"
            "1. 标题：为视频拟定一个正式的学术/教育标题。\n"
            "2. 逻辑分段：将视频划分为 5-10 个关键教学环节，每个环节需包含：\n"
            "   - timestamp: 段落开始的时间点（秒）。\n"
            "   - title: 环节标题。\n"
            "   - points: 3-5个关于该段内容的详细逻辑要点（如状态描述、变化过程、解决方案等）。\n"
            "3. 知识小结表：提取视频中的核心知识点，以列表形式返回，包含知识点名称、核心内容、学习/应用重点、难度系数（用星星表示，如 ⭐⭐）。\n"
            "4. 关键标签：提取视频的3个核心关键词或分类标签。\n"
            "5. 专业术语表：提取视频中的专业术语、难懂词汇或行业黑话，并提供通俗易懂的解释。\n"
            "标题要求：不要输出 BV 号、纯链接、纯文件名；如果提供了原始标题参考，请基于字幕内容提炼更好的标题。\n"
            "请严格以 JSON 格式输出，不要使用 Markdown 代码块；不要在字符串里插入未转义的换行/制表符；输出必须是可被标准 JSON 解析器解析的合法 JSON。\n"
            "格式如下：\n"
            "{\n"
            '  "title": "视频课程标题",\n'
            '  "summary": "全视频的总体摘要",\n'
            '  "tags": ["标签1", "标签2", "标签3"],\n'
            '  "terms": [\n'
            '    {"term": "专业术语", "definition": "通俗易懂的解释"}\n'
            '  ],\n'
            '  "segments": [\n'
            '    {"timestamp": 12.5, "title": "段落标题", "points": ["要点1", "要点2"]}\n'
            '  ],\n'
            '  "knowledge_table": [\n'
            '    {"point": "知识点名称", "content": "核心内容", "key_note": "学习重点", "difficulty": "⭐⭐"}\n'
            '  ]\n'
            "}"
        )

        user_input = transcript[:15000]
        if source_title:
            user_input += "\n\n[原始标题参考]\n" + source_title + "\n"
        if image_context:
            user_input += image_context

        models: list[str] = []
        primary_model = self.config.get("llm_model")
        if primary_model:
            models.append(primary_model)
        fallback_model = os.getenv("LLM_MODEL", "").strip()
        if fallback_model and fallback_model not in models:
            models.append(fallback_model)

        last_error = None
        last_preview = ""
        for model_name in models:
            try:
                def _call(with_response_format: bool):
                    kwargs = {"response_format": {"type": "json_object"}} if with_response_format else {}
                    return self.client.chat.completions.create(
                        model=model_name,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_input},
                        ],
                        **kwargs,
                    )

                try:
                    response = _call(with_response_format=True)
                except Exception:
                    response = _call(with_response_format=False)

                content = (response.choices[0].message.content or "").strip()
                try:
                    return _parse_json_best_effort(content)
                except Exception as parse_exc:
                    last_preview = re.sub(r"\s+", " ", content)[:600]
                    raise parse_exc
            except Exception as exc:
                last_error = exc
                continue

        if last_preview:
            print(f"LLM 输出片段: {last_preview}")
        print(f"LLM 调用失败: {last_error}")
        return None

    def _ffmpeg_grab_frame(self, ts: float, output_name: str) -> bool:
        """调用已解析的 ffmpeg 二进制按时间戳抓帧，附带超时保护与路径安全检查。"""
        if self.video_path.startswith("-"):
            return False
        try:
            args = [
                _FFMPEG_BIN,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                str(max(0.0, ts)),
                "-i",
                self.video_path,
                "-frames:v",
                "1",
                "-q:v",
                "4",
                "-y",
                output_name,
            ]
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            return result.returncode == 0 and os.path.exists(output_name) and os.path.getsize(output_name) > 0
        except Exception:
            return False

    def capture_best_frame(self, timestamp: float, output_name: str) -> str | None:
        """在指定时间戳窗口内多点采样，挑选拉普拉斯清晰度最高的一帧。"""
        cap = cv2.VideoCapture(self.video_path)
        if not cap.isOpened():
            return output_name if self._ffmpeg_grab_frame(float(timestamp), output_name) else None

        best_frame = None
        max_variance = -1.0
        base_ts = float(timestamp) + self.config["capture_offset"]
        duration_s = None
        end_guard = 0.25

        try:
            fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
            frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
            duration_s = (frame_count / fps) if fps > 0.1 and frame_count > 1 else None
            if duration_s is not None and duration_s > end_guard:
                base_ts = max(0.0, min(base_ts, duration_s - end_guard))

            sample_offsets = [-1.0, 0.0, 1.5, 3.0]
            if duration_s is not None and duration_s > end_guard and base_ts + max(sample_offsets) > duration_s - end_guard:
                sample_offsets = [-3.0, -1.5, -0.5, 0.0]

            for offset in sample_offsets:
                target_ts = base_ts + offset
                if duration_s is not None and duration_s > end_guard:
                    target_ts = max(0.0, min(target_ts, duration_s - end_guard))
                if target_ts < 0:
                    continue
                cap.set(cv2.CAP_PROP_POS_MSEC, target_ts * 1000.0)
                ret, frame = cap.read()
                if ret and frame is not None:
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    variance = float(cv2.Laplacian(gray, cv2.CV_64F).var())
                    if variance > max_variance:
                        max_variance = variance
                        best_frame = frame
        finally:
            cap.release()

        if best_frame is not None and cv2.imwrite(output_name, best_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85]):
            return output_name

        fallback_ts = base_ts
        if duration_s is not None and duration_s > end_guard:
            fallback_ts = max(0.0, min(fallback_ts, duration_s - end_guard))
        if self._ffmpeg_grab_frame(fallback_ts, output_name):
            return output_name
        if self._ffmpeg_grab_frame(max(0.0, fallback_ts - 1.0), output_name):
            return output_name
        return None

    def parallel_screenshots(self, segments: list) -> None:
        """多线程并行截取关键帧；仅在截图成功落盘后才写入 image_path，避免生成 404 坏链。"""
        if not isinstance(segments, list) or not segments:
            return
        max_workers = min(4, len(segments))
        submitted: list[tuple[dict, str, object]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for i, seg in enumerate(segments):
                if not isinstance(seg, dict) or "timestamp" not in seg:
                    continue
                ts = seg["timestamp"]
                img_name = f"keyframe_{i:02d}_{int(ts)}s.jpg"
                img_path = os.path.join(self.img_dir, img_name)
                future = executor.submit(self.capture_best_frame, ts, img_path)
                submitted.append((seg, f"images/{img_name}", future))

            for seg, rel_path, future in submitted:
                try:
                    captured = future.result()
                    if captured and os.path.exists(captured):
                        seg["image_path"] = rel_path
                except Exception as exc:
                    print(f"关键帧截取异常 ({rel_path}): {exc}")

    def generate_markdown(self, data: dict, filename: str = "final_report.md") -> str:
        """将结构化分析结果渲染为标准 Markdown 深度学习笔记。"""
        path = os.path.join(self.output_dir, filename)
        segments = data.get("segments", [])
        if isinstance(segments, dict):
            try:
                segments = [segments[k] for k in sorted(segments.keys(), key=lambda x: float(x))]
            except Exception:
                segments = list(segments.values())
        if not isinstance(segments, list):
            segments = []

        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# {data.get('title', '视频深度分析报告')}\n\n")
            f.write(f"**生成时间**: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
            f.write("## 💡 核心摘要\n")
            f.write(f"{data.get('summary', '无摘要')}\n\n")
            f.write("---\n\n")
            f.write("## 🎬 教学/剧情解析\n\n")

            for i, seg in enumerate(segments):
                if not isinstance(seg, dict):
                    continue
                timestamp = seg.get("timestamp", 0)
                t_str = time.strftime("%H:%M:%S", time.gmtime(timestamp if isinstance(timestamp, (int, float)) else 0))
                img = seg.get("image_path", "")
                title = seg.get("title", "未命名段落")
                f.write(f"### {i + 1}. {title} `{t_str}`\n\n")
                if img:
                    f.write(f"![{title}]({img})\n\n")
                points = seg.get("points", [])
                if isinstance(points, list):
                    for pt in points:
                        f.write(f"- {pt}\n")
                f.write("\n")

            knowledge_table = data.get("knowledge_table")
            if isinstance(knowledge_table, dict):
                knowledge_table = list(knowledge_table.values())
            if isinstance(knowledge_table, list) and knowledge_table:
                f.write("---\n\n")
                f.write("## 📚 知识小结\n\n")
                f.write("| 知识点 | 核心内容 | 学习/应用重点 | 难度系数 |\n")
                f.write("| :--- | :--- | :--- | :--- |\n")
                for item in knowledge_table:
                    if not isinstance(item, dict):
                        item = {"point": str(item), "content": "", "key_note": "", "difficulty": ""}
                    p = str(item.get("point", "")).replace("\n", " ")
                    c = str(item.get("content", "")).replace("\n", " ")
                    k = str(item.get("key_note", "")).replace("\n", " ")
                    d = str(item.get("difficulty", "")).replace("\n", " ")
                    f.write(f"| **{p}** | {c} | {k} | {d} |\n")
        return path

    def log(self, message: str) -> None:
        """输出进度日志并触发外部进度回调。"""
        print(message)
        if self.progress_callback:
            self.progress_callback(message)

    def run(self):
        """执行完整的音视频分析管线，并在 finally 中确保清理临时音频与 HTTP 客户端。"""
        overall_start = time.time()
        audio_path = ""
        try:
            self.log(">>> 1. 快速抽取音频流...")
            t0 = time.time()
            audio_path = self.extract_audio_stream_copy()
            self.log(f"   [耗时] 音频提取: {time.time() - t0:.2f} 秒")

            t1 = time.time()
            transcript = self.fast_transcribe(audio_path)
            self.log(f"   [耗时] ASR 转录: {time.time() - t1:.2f} 秒")

            if not transcript or not transcript.strip():
                self.log("❌ 未检测到有效字幕，停止分析")
                has_video = self.has_video_stream()
                return {
                    "title": "未检测到字幕",
                    "summary": "视频中未检测到有效语音或字幕。",
                    "segments": [],
                    "knowledge_table": [],
                    "raw_transcript": "",
                    "media_type": "video" if has_video else "audio",
                    "no_subtitles": True,
                }

            t2 = time.time()
            ai_analysis = self.analyze_segments_with_llm(transcript)
            self.log(f"   [耗时] LLM 分析: {time.time() - t2:.2f} 秒")

            if ai_analysis:
                has_video = self.has_video_stream()
                ai_analysis["media_type"] = "video" if has_video else "audio"
                if has_video:
                    t3 = time.time()
                    self.parallel_screenshots(ai_analysis.get("segments", []))
                    self.log(f"   [耗时] 并行截图: {time.time() - t3:.2f} 秒")

                t4 = time.time()
                self.generate_markdown(ai_analysis)
                self.log(f"   [耗时] 报告生成: {time.time() - t4:.2f} 秒")
                self.log(f"\n✅ 全部完成！总耗时: {time.time() - overall_start:.2f} 秒")
                ai_analysis["raw_transcript"] = transcript
                return ai_analysis

            self.log("❌ LLM 分析失败，无法生成报告")
            return None
        except Exception as exc:
            self.log(f"运行过程中发生错误: {exc}")
            return None
        finally:
            if audio_path and os.path.exists(audio_path):
                try:
                    os.remove(audio_path)
                except OSError:
                    pass
            self.close()


if __name__ == "__main__":
    if not os.path.exists(VIDEO_PATH):
        print(f"视频文件不存在: {VIDEO_PATH}")
        print("请在 .env 中设置 VIDEO_PATH 或确保当前目录下有 input.mp4")
    else:
        analyzer = FastVideoAnalyzer(VIDEO_PATH, OUTPUT_DIR)
        analyzer.run()
