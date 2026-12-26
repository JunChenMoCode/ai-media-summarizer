"""
MinIO 对象存储访问封装模块。

职责：
1. 线程安全地维护内部操作客户端与浏览器对外签名客户端（修复 Docker 环境下 MINIO_PUBLIC_BASE_URL 失效问题）；
2. 缓存桶存在状态，彻底消除列表页/详情页的 N+1 次 bucket_exists() 同步网络往返；
3. 规范并校验对象路径，拒绝路径穿越字符（..）；
4. 提供上传、下载、存在性校验、ETag MD5 获取与目录清理等原子操作。
"""

from __future__ import annotations

import io
import mimetypes
import os
import threading
from datetime import timedelta
from urllib.parse import urlparse

from .security import has_path_traversal

try:
    from minio import Minio
except Exception:
    Minio = None

_CLIENT_LOCK = threading.Lock()
_MINIO_CLIENT = None
_MINIO_PUBLIC_CLIENT = None
_ENSURED_BUCKETS: set[str] = set()


def minio_enabled() -> bool:
    """
    通过 MINIO_ENDPOINT 是否存在来判断是否启用 MinIO。
    """
    return bool(os.getenv("MINIO_ENDPOINT", "").strip())


def _minio_bucket() -> str:
    """读取目标存储桶名称，默认为 leader。"""
    return os.getenv("MINIO_BUCKET", "leader").strip() or "leader"


def _minio_region() -> str:
    """读取签名使用的 Region，显式指定可避免 presign 触发额外网络探测。"""
    return (os.getenv("MINIO_REGION", "") or "us-east-1").strip() or "us-east-1"


def _minio_secure() -> bool:
    """读取内部连接是否启用 HTTPS。"""
    v = (os.getenv("MINIO_SECURE", "") or "").strip().lower()
    return v in ("1", "true", "yes", "y")


def _minio_credentials() -> tuple[str, str, str]:
    """读取并校验 MinIO 连接必需凭据。"""
    endpoint = (os.getenv("MINIO_ENDPOINT", "") or "").strip()
    access_key = (os.getenv("MINIO_ACCESS_KEY", "") or "").strip()
    secret_key = (os.getenv("MINIO_SECRET_KEY", "") or "").strip()
    if not endpoint or not access_key or not secret_key:
        raise RuntimeError("MinIO 配置不完整，请设置 MINIO_ENDPOINT/MINIO_ACCESS_KEY/MINIO_SECRET_KEY")
    return endpoint, access_key, secret_key


def _minio_public_base_url() -> str:
    """
    MinIO 对外访问的 base URL。
    优先读取 MINIO_PUBLIC_BASE_URL，未配置时由 MINIO_ENDPOINT 拼接。
    """
    v = (os.getenv("MINIO_PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    if v:
        return v
    endpoint = (os.getenv("MINIO_ENDPOINT", "") or "").strip()
    scheme = "https" if _minio_secure() else "http"
    return f"{scheme}://{endpoint}".rstrip("/")


def minio_get_client():
    """
    获取全局复用的内部 MinIO 客户端（线程安全懒初始化）。
    """
    global _MINIO_CLIENT
    if _MINIO_CLIENT is not None:
        return _MINIO_CLIENT

    with _CLIENT_LOCK:
        if _MINIO_CLIENT is not None:
            return _MINIO_CLIENT
        if not minio_enabled():
            raise RuntimeError("MinIO 未启用")
        if Minio is None:
            raise RuntimeError("缺少 minio 依赖，请先 pip install minio")

        endpoint, access_key, secret_key = _minio_credentials()
        _MINIO_CLIENT = Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=_minio_secure(),
            region=_minio_region(),
        )
        return _MINIO_CLIENT


def _minio_get_presign_client():
    """
    获取用于生成浏览器可访问预签名 URL 的客户端。

    说明：
    - 当配置了 MINIO_PUBLIC_BASE_URL（如宿主机 http://localhost:9000）且与容器内部
      MINIO_ENDPOINT（如 minio:9000）不同时，使用公开域名构造独立签名客户端；
    - 显式传入 region，使 SigV4 签名完全在本地计算，不会向公开地址发起网络请求。
    """
    global _MINIO_PUBLIC_CLIENT
    public_raw = (os.getenv("MINIO_PUBLIC_BASE_URL", "") or "").strip()
    if not public_raw:
        return minio_get_client()

    if _MINIO_PUBLIC_CLIENT is not None:
        return _MINIO_PUBLIC_CLIENT

    with _CLIENT_LOCK:
        if _MINIO_PUBLIC_CLIENT is not None:
            return _MINIO_PUBLIC_CLIENT
        if Minio is None:
            raise RuntimeError("缺少 minio 依赖，请先 pip install minio")

        endpoint, access_key, secret_key = _minio_credentials()
        parsed = urlparse(public_raw if "://" in public_raw else f"http://{public_raw}")
        pub_endpoint = (parsed.netloc or "").strip() or endpoint
        pub_secure = parsed.scheme.lower() == "https" if parsed.scheme else _minio_secure()

        if pub_endpoint == endpoint and pub_secure == _minio_secure():
            _MINIO_PUBLIC_CLIENT = minio_get_client()
        else:
            _MINIO_PUBLIC_CLIENT = Minio(
                pub_endpoint,
                access_key=access_key,
                secret_key=secret_key,
                secure=pub_secure,
                region=_minio_region(),
            )
        return _MINIO_PUBLIC_CLIENT


def minio_ensure_bucket() -> None:
    """
    确保目标存储桶已创建（进程内缓存已确认的桶名，避免每次操作都触发 HEAD 往返）。
    """
    bucket = _minio_bucket()
    if bucket in _ENSURED_BUCKETS:
        return

    with _CLIENT_LOCK:
        if bucket in _ENSURED_BUCKETS:
            return
        client = minio_get_client()
        if not client.bucket_exists(bucket):
            client.make_bucket(bucket)
        _ENSURED_BUCKETS.add(bucket)


def guess_content_type(path: str) -> str:
    """根据文件路径猜测 MIME 类型。"""
    t, _ = mimetypes.guess_type(path)
    return t or "application/octet-stream"


def minio_object_key(*parts: str) -> str:
    """
    统一拼接对象 key，清理多余斜杠并校验不存在路径穿越段（..）。
    """
    cleaned_parts = [str(p).strip("/").replace("\\", "/") for p in parts if p is not None and str(p) != ""]
    key = "/".join(cleaned_parts)
    if has_path_traversal(key):
        raise ValueError(f"非法的对象路径: {key}")
    return key


def minio_public_url(object_key: str) -> str:
    """拼接公开直链 URL（仅适用于公开读桶）。"""
    base = _minio_public_base_url()
    bucket = _minio_bucket()
    return f"{base}/{bucket}/{object_key.lstrip('/')}"


def minio_presigned_url(object_key: str, days: int = 7) -> str:
    """
    生成浏览器可直连的预签名 GET URL。
    """
    minio_ensure_bucket()
    client = _minio_get_presign_client()
    bucket = _minio_bucket()
    return client.presigned_get_object(bucket, object_key, expires=timedelta(days=days))


def minio_presigned_put_url(object_key: str, hours: int = 1) -> str:
    """
    生成浏览器直传 MinIO 用的预签名 PUT URL。
    """
    minio_ensure_bucket()
    client = _minio_get_presign_client()
    bucket = _minio_bucket()
    return client.presigned_put_object(bucket, object_key, expires=timedelta(hours=hours))


def minio_upload_file(local_path: str, object_key: str, content_type: str | None = None) -> str:
    """
    上传本地文件到 MinIO，并返回可访问的预签名 GET URL。
    """
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    ct = content_type or guess_content_type(local_path)
    client.fput_object(bucket, object_key, local_path, content_type=ct)
    return minio_presigned_url(object_key)


def minio_upload_stream(stream, object_key: str, length: int | None, content_type: str | None = None) -> str:
    """上传流对象到 MinIO 并返回预签名 GET URL。"""
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    ct = (content_type or "").strip() or "application/octet-stream"
    size = int(length) if isinstance(length, int) else -1
    if size < 0:
        client.put_object(bucket, object_key, stream, length=-1, part_size=10 * 1024 * 1024, content_type=ct)
    else:
        client.put_object(bucket, object_key, stream, length=size, content_type=ct)
    return minio_presigned_url(object_key)


def minio_upload_bytes(data: bytes, object_key: str, content_type: str | None = None) -> str:
    """上传内存字节流到 MinIO。"""
    return minio_upload_stream(io.BytesIO(data), object_key, len(data), content_type=content_type)


def minio_object_exists(object_key: str) -> bool:
    """检查对象是否存在。"""
    if not minio_enabled():
        return False
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    try:
        client.stat_object(bucket, object_key)
        return True
    except Exception:
        return False


def minio_object_etag_md5(object_key: str) -> str:
    """读取单分片上传对象的 32 位十六进制 ETag 作为 MD5 快捷路径。"""
    if not minio_enabled():
        return ""
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    try:
        stat = client.stat_object(bucket, object_key)
        etag = (getattr(stat, "etag", "") or "").strip().strip('"').lower()
        if len(etag) == 32 and all(c in "0123456789abcdef" for c in etag):
            return etag
        return ""
    except Exception:
        return ""


def minio_download_to_file(object_key: str, local_path: str) -> None:
    """将对象下载到本地临时文件。"""
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    client.fget_object(bucket, object_key, local_path)


def normalize_video_object_key(video_ref: str) -> str:
    """
    将前端传来的 video_path 规范成 MinIO object_key，并拦截路径穿越。
    """
    ref = (video_ref or "").replace("\\", "/").lstrip("/")
    if not ref:
        return ""
    if has_path_traversal(ref):
        raise ValueError(f"非法的视频对象路径: {video_ref}")
    if ref.startswith(("uploads/", "outputs/", "files/")):
        return ref
    return minio_object_key("uploads", ref)


def minio_remove_object(object_key: str) -> None:
    """安全删除单个对象（忽略不存在等非致命错误）。"""
    if not minio_enabled():
        return
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    try:
        client.remove_object(bucket, object_key)
    except Exception:
        pass


def minio_remove_folder(prefix: str) -> None:
    """递归删除指定前缀下的全部对象。"""
    if not minio_enabled():
        return
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()

    objects = client.list_objects(bucket, prefix=prefix, recursive=True)
    for obj in objects:
        try:
            client.remove_object(bucket, obj.object_name)
        except Exception:
            pass


def extract_job_id_from_object_key(object_key: str) -> str:
    """从 uploads/<job_id>/... 中提取 job_id。"""
    k = (object_key or "").replace("\\", "/").lstrip("/")
    if k.startswith("uploads/"):
        rest = k[len("uploads/"):]
        if "/" in rest:
            return rest.split("/", 1)[0]
    return ""


def minio_upload_tree(local_dir: str, object_prefix: str) -> None:
    """
    递归上传整个本地目录到指定 MinIO 前缀下。
    """
    minio_ensure_bucket()
    client = minio_get_client()
    bucket = _minio_bucket()
    prefix = minio_object_key(object_prefix)
    for root, _, files in os.walk(local_dir):
        for fn in files:
            local_path = os.path.join(root, fn)
            rel = os.path.relpath(local_path, local_dir).replace(os.sep, "/")
            object_key = minio_object_key(prefix, rel)
            client.fput_object(bucket, object_key, local_path, content_type=guess_content_type(local_path))
