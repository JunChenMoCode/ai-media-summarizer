"""
分类文件夹管理路由模块。

改进要点：
1. 显式透传 HTTPException，修复原先将所有 404 错吞为 500 的缺陷；
2. 利用 model_fields_set 区分“未传 parent_id”与“显式传 parent_id=None（移回根目录）”；
3. 捕获环路校验抛出的 ValueError 并返回 400；
4. 所有同步 MySQL 调用放至线程池执行，避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .mysql_store import (
    _UNSET,
    create_folder,
    delete_folder,
    list_folders,
    move_asset_to_folder,
    update_folder,
)

router = APIRouter()


class FolderCreate(BaseModel):
    """创建分类请求体。"""

    name: str
    parent_id: int | None = None


class FolderUpdate(BaseModel):
    """更新分类请求体。"""

    name: str | None = None
    parent_id: int | None = None


class MoveAssetRequest(BaseModel):
    """移动资产归属分类请求体。"""

    folder_id: int | None


def _build_folder_tree(folders: list[dict]) -> list[dict]:
    """
    将扁平分类列表组装为树结构；若存在孤立父引用则安全降级为根节点。
    """
    folder_map = {f["id"]: {**f, "children": []} for f in folders}
    roots: list[dict] = []
    for f in folders:
        node = folder_map[f["id"]]
        pid = f["parent_id"]
        if pid and pid in folder_map and pid != f["id"]:
            folder_map[pid]["children"].append(node)
        else:
            roots.append(node)
    return roots


@router.post("/folders")
async def create_new_folder(folder: FolderCreate):
    """创建新分类文件夹。"""
    name = (folder.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="分类名称不能为空")
    try:
        folder_id = await asyncio.to_thread(create_folder, name, folder.parent_id)
        return {"status": "success", "id": folder_id}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/folders")
async def get_folders():
    """查询全部分类并以树状结构返回。"""
    try:
        folders = await asyncio.to_thread(list_folders)
        return {"status": "success", "folders": _build_folder_tree(folders)}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.patch("/folders/{folder_id}")
async def update_existing_folder(folder_id: int, update: FolderUpdate):
    """更新分类名称或父分类（支持显式将 parent_id 设为 null 移回根目录）。"""
    try:
        parent_arg = update.parent_id if "parent_id" in update.model_fields_set else _UNSET
        name_arg = update.name.strip() if update.name is not None else None
        if name_arg is not None and not name_arg:
            raise HTTPException(status_code=400, detail="分类名称不能为空")
        success = await asyncio.to_thread(update_folder, folder_id, name_arg, parent_arg)
        if not success:
            raise HTTPException(status_code=404, detail="Folder not found or update failed")
        return {"status": "success"}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.delete("/folders/{folder_id}")
async def delete_existing_folder(folder_id: int):
    """删除分类文件夹。"""
    try:
        success = await asyncio.to_thread(delete_folder, folder_id)
        if not success:
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/assets/{video_md5}/move")
async def move_asset(video_md5: str, req: MoveAssetRequest):
    """将指定资产移动到目标分类（folder_id=null 表示移至未分类）。"""
    try:
        success = await asyncio.to_thread(move_asset_to_folder, video_md5, req.folder_id)
        if not success:
            raise HTTPException(status_code=404, detail="Asset not found")
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
