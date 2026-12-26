"""
FastAPI 应用工厂与生命周期管理模块。

职责：
1. 在最早阶段调用 bootstrap_env() 加载环境变量；
2. 在 lifespan 内按顺序初始化 MySQL Schema、恢复后台任务队列并拉起 worker_loop；
3. 配置平衡模式 CORS 白名单与可选 API_AUTH_TOKEN 鉴权中间件；
4. 注册业务路由、健康检查端点与静态文件挂载。
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .analyze import router as analyze_router
from .capture import router as capture_router
from .core import bootstrap_env
from .file_routes import router as file_router
from .folder_routes import router as folder_router
from .llm_routes import router as llm_router
from .minio_routes import router as minio_router
from .mysql_store import mysql_enabled, mysql_init
from .ocr import router as ocr_router
from .security import get_api_auth_token, get_cors_settings, verify_api_token_value
from .task_store import init_task_store
from .task_worker import worker_loop
from .tasks_routes import router as tasks_router
from .translate_routes import router as translate_router
from .video import router as video_router

logger = logging.getLogger(__name__)

# 不需要 Token 鉴权的公开路径前缀
_PUBLIC_PATHS = frozenset({"/health", "/docs", "/openapi.json", "/redoc"})


def _extract_request_token(request: Request) -> str:
    """
    从 HTTP 请求头（Authorization: Bearer / X-API-Token）提取鉴权令牌。
    """
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return (request.headers.get("X-API-Token") or "").strip()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    应用生命周期钩子：
    - 启动时先初始化数据库表与索引，再从数据库恢复队列并启动后台 Worker；
    - 关闭时优雅取消后台 Worker。
    """
    if mysql_enabled():
        try:
            await asyncio.to_thread(mysql_init)
        except Exception as exc:
            logger.error("MySQL 初始化失败: %s", exc)

    init_task_store(asyncio.get_running_loop())
    worker_task = asyncio.create_task(worker_loop())
    yield
    worker_task.cancel()
    try:
        await worker_task
    except asyncio.CancelledError:
        pass


def create_app() -> FastAPI:
    """
    创建并装配 FastAPI 应用实例。
    """
    bootstrap_env()

    app = FastAPI(title="Summary Studio API", lifespan=lifespan)

    allow_origins, allow_origin_regex = get_cors_settings()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_origin_regex=allow_origin_regex,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["*"],
    )

    @app.middleware("http")
    async def optional_api_token_middleware(request: Request, call_next):
        """
        可选鉴权中间件：
        - 当环境变量 API_AUTH_TOKEN 未配置时直接放行（保持本地单人零配置兼容）；
        - 配置 API_AUTH_TOKEN 后，除预检与健康检查外均校验 Bearer / X-API-Token。
        """
        if not get_api_auth_token():
            return await call_next(request)
        if request.method == "OPTIONS" or request.url.path in _PUBLIC_PATHS or request.url.path.startswith("/static/"):
            return await call_next(request)

        token = _extract_request_token(request)
        if not verify_api_token_value(token):
            return JSONResponse(status_code=401, content={"detail": "未授权访问：缺少或无效的 API Token"})
        return await call_next(request)

    @app.get("/health", tags=["system"])
    async def health_check():
        """提供给 Docker/运维探针使用的轻量健康检查接口。"""
        return {"status": "ok"}

    # 按业务领域注册路由
    app.include_router(minio_router)
    app.include_router(video_router)
    app.include_router(file_router)
    app.include_router(tasks_router, prefix="/tasks", tags=["tasks"])
    app.include_router(folder_router)
    app.include_router(analyze_router)
    app.include_router(translate_router)
    app.include_router(ocr_router)
    app.include_router(llm_router)
    app.include_router(capture_router)

    # 挂载本地静态存储目录（仅存放受白名单校验的文档文件）
    storage_dir = os.path.join(os.getcwd(), "storage")
    os.makedirs(storage_dir, exist_ok=True)
    app.mount("/static", StaticFiles(directory=storage_dir), name="static")

    return app


# uvicorn 默认入口：`main:app`
app = create_app()
