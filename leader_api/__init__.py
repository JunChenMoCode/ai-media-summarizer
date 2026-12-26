"""
后端 API 包。

采用 PEP 562 延迟导出 `app` 与 `create_app`：
- 保持 `from leader_api import app, create_app` 与 `main:app` 启动方式 100% 兼容；
- 单独导入 `leader_api.security` / `leader_api.config_service` 等子模块时，不再隐式触发全量路由与重型依赖加载。
"""

from __future__ import annotations

__all__ = ["app", "create_app"]


def __getattr__(name: str):
    if name in ("app", "create_app"):
        from . import app as app_module

        return getattr(app_module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
