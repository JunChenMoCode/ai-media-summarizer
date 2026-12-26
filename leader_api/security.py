"""
后端安全基础模块。

职责：
1. 统一校验外链 URL，阻断 file:// 等非 HTTP(S) 协议以及内网/环回/云元数据 SSRF 访问；
2. 提供带重定向二次校验与字节上限控制的安全流式下载方法（同步 urllib 与异步 aiohttp）；
3. 统一解析 CORS 配置与可选 API_AUTH_TOKEN 鉴权校验；
4. 提供路径穿越检测与上传文件扩展名白名单校验。
"""

from __future__ import annotations

import ipaddress
import os
import secrets
import socket
import urllib.error
import urllib.request
from typing import Iterable
from urllib.parse import urljoin, urlparse

from .core import env_bool

# 默认单次外链下载最大字节数限制，避免 OOM 或磁盘耗尽
DEFAULT_MAX_FILE_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))
DEFAULT_MAX_MEDIA_BYTES = int(os.getenv("MAX_MEDIA_DOWNLOAD_BYTES", str(2 * 1024 * 1024 * 1024)))
DEFAULT_MAX_IMAGE_BYTES = int(os.getenv("OCR_MAX_IMAGE_BYTES", str(8 * 1024 * 1024)))
DEFAULT_MAX_REDIRECTS = 5

# 允许上传与静态存储的文档扩展名白名单（禁止 .html/.svg/.js 等同源 XSS 风险类型）
ALLOWED_DOCUMENT_EXTS = frozenset({".pdf", ".docx", ".pptx", ".txt", ".md"})
# 显式提示不支持的旧版二进制 Office 扩展名
LEGACY_BINARY_OFFICE_EXTS = frozenset({".doc", ".ppt"})


def _get_configured_minio_netlocs() -> set[str]:
    """
    提取当前环境配置的 MinIO 内部与对外访问 host[:port] 集合。
    用于在受控接口（如课件 OCR、视频分析）中放行自身对象存储的预签名地址。
    """
    netlocs: set[str] = set()
    endpoint = (os.getenv("MINIO_ENDPOINT", "") or "").strip()
    if endpoint:
        parsed_ep = urlparse(endpoint if "://" in endpoint else f"http://{endpoint}")
        if parsed_ep.netloc:
            netlocs.add(parsed_ep.netloc.lower())

    public_base = (os.getenv("MINIO_PUBLIC_BASE_URL", "") or "").strip()
    if public_base:
        parsed_pub = urlparse(public_base if "://" in public_base else f"http://{public_base}")
        if parsed_pub.netloc:
            netlocs.add(parsed_pub.netloc.lower())

    return netlocs


def _is_forbidden_ip(ip_str: str) -> bool:
    """
    判断 IP 地址是否属于禁止访问的私网、环回、链路本地、保留或云元数据网段。
    """
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_minio_allowed_url(parsed) -> bool:
    """
    判断 URL 是否指向本服务配置的 MinIO 服务主机及对应桶前缀。
    """
    netloc = (parsed.netloc or "").lower()
    if not netloc or netloc not in _get_configured_minio_netlocs():
        return False
    bucket = (os.getenv("MINIO_BUCKET", "leader") or "leader").strip().strip("/")
    path = (parsed.path or "").lstrip("/")
    if not bucket:
        return True
    return path == bucket or path.startswith(f"{bucket}/")


def validate_outbound_url(url: str, *, allow_minio_host: bool = False) -> str:
    """
    校验外部请求 URL 的安全性：
    - 仅允许 http / https 协议（彻底阻断 file://、gopher://、ftp:// 等）；
    - 默认禁止解析到环回、私有网段、链路本地及云元数据 IP（防止 SSRF）；
    - 当 allow_minio_host=True 时，允许访问当前配置的 MinIO 自身桶路径；
    - 如需在纯内网环境访问自建内网媒体地址，可显式设置环境变量 ALLOW_PRIVATE_NETWORK_URLS=true。
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("URL 不能为空")

    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"不支持的 URL 协议: {parsed.scheme or 'empty'}，仅允许 http/https")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("URL 缺少有效主机名")

    if allow_minio_host and _is_minio_allowed_url(parsed):
        return cleaned

    # 显式开启内网放行时仅保留协议和主机校验
    if env_bool("ALLOW_PRIVATE_NETWORK_URLS", False):
        return cleaned

    # 先拦截常见本机别名
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local"):
        raise ValueError("出于安全限制，禁止访问本地或内网地址")

    # 直接是 IP 字面量时立即判定
    try:
        ipaddress.ip_address(hostname)
        if _is_forbidden_ip(hostname):
            raise ValueError("出于安全限制，禁止访问内网、环回或元数据 IP")
        return cleaned
    except ValueError as ip_err:
        if "禁止访问" in str(ip_err):
            raise

    # 对域名做 DNS 解析，确认全部解析结果均非受限 IP
    try:
        addr_infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析目标主机名 {hostname}: {exc}") from exc

    resolved_ips = {info[4][0] for info in addr_infos if info and info[4]}
    if not resolved_ips:
        raise ValueError(f"目标主机名未解析到有效 IP: {hostname}")

    for ip_str in resolved_ips:
        if _is_forbidden_ip(ip_str):
            raise ValueError("出于安全限制，目标域名解析到了受限的内网/保留地址")

    return cleaned


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """
    带跳转目标安全校验的 urllib 重定向处理器，防止通过 301/302 绕过 SSRF 检查。
    """

    def __init__(self, *, allow_minio_host: bool = False, max_redirects: int = DEFAULT_MAX_REDIRECTS):
        super().__init__()
        self._allow_minio_host = allow_minio_host
        self._max_redirects = max_redirects
        self._redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirect_count += 1
        if self._redirect_count > self._max_redirects:
            raise urllib.error.HTTPError(newurl, code, "重定向次数过多", headers, fp)
        resolved_url = urljoin(req.full_url, newurl)
        validate_outbound_url(resolved_url, allow_minio_host=self._allow_minio_host)
        return super().redirect_request(req, fp, code, msg, headers, resolved_url)


def _build_safe_opener(*, allow_minio_host: bool = False) -> urllib.request.OpenerDirector:
    """
    创建启用安全重定向校验的 urllib opener。
    """
    return urllib.request.build_opener(_SafeRedirectHandler(allow_minio_host=allow_minio_host))


def safe_head_content_type(url: str, *, timeout: float = 10.0, allow_minio_host: bool = False) -> str:
    """
    安全发送 HEAD 请求并提取小写主 Content-Type。
    """
    safe_url = validate_outbound_url(url, allow_minio_host=allow_minio_host)
    opener = _build_safe_opener(allow_minio_host=allow_minio_host)
    req = urllib.request.Request(safe_url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=timeout) as resp:
        return (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()


def safe_download_bytes(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    timeout: float = 20.0,
    allow_minio_host: bool = False,
) -> tuple[bytes, str]:
    """
    安全下载远端资源到内存，强制执行 URL/重定向校验与字节上限。
    返回 (字节内容, Content-Type)。
    """
    safe_url = validate_outbound_url(url, allow_minio_host=allow_minio_host)
    opener = _build_safe_opener(allow_minio_host=allow_minio_host)
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=timeout) as resp:
        content_type = (resp.headers.get("Content-Type") or "").strip()
        buf = bytearray()
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise RuntimeError(f"下载内容超过大小上限 ({max_bytes} bytes)")
        if not buf:
            raise RuntimeError("远端响应内容为空")
        return bytes(buf), content_type


def safe_download_to_file(
    url: str,
    dest_path: str,
    *,
    max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    timeout: float = 60.0,
    allow_minio_host: bool = False,
) -> str:
    """
    安全流式下载远端文件到本地磁盘，强制执行 URL/重定向校验与字节上限。
    返回响应的 Content-Type。
    """
    safe_url = validate_outbound_url(url, allow_minio_host=allow_minio_host)
    opener = _build_safe_opener(allow_minio_host=allow_minio_host)
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0"})
    total = 0
    with opener.open(req, timeout=timeout) as resp, open(dest_path, "wb") as out:
        content_type = (resp.headers.get("Content-Type") or "").strip()
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"下载文件超过大小上限 ({max_bytes} bytes)")
            out.write(chunk)
        return content_type


async def async_safe_download_bytes(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    timeout_sec: float = 30.0,
    allow_minio_host: bool = False,
) -> tuple[bytes, str, str]:
    """
    基于 aiohttp 的安全异步流式下载：
    - 关闭自动重定向，手动校验每一跳重定向目标，彻底防 SSRF 绕过；
    - 强制超时与最大读取字节数，防止 OOM。
    返回 (字节内容, Content-Type, 最终 URL)。
    """
    import aiohttp

    current_url = validate_outbound_url(url, allow_minio_host=allow_minio_host)
    client_timeout = aiohttp.ClientTimeout(total=timeout_sec)

    async with aiohttp.ClientSession(timeout=client_timeout, headers={"User-Agent": "Mozilla/5.0"}) as session:
        for _ in range(DEFAULT_MAX_REDIRECTS + 1):
            async with session.get(current_url, allow_redirects=False) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise RuntimeError(f"远端返回重定向但缺少 Location (HTTP {resp.status})")
                    current_url = validate_outbound_url(
                        urljoin(current_url, location),
                        allow_minio_host=allow_minio_host,
                    )
                    continue

                if resp.status != 200:
                    raise RuntimeError(f"下载失败: HTTP {resp.status}")

                content_length = resp.headers.get("Content-Length")
                if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                    raise RuntimeError(f"远端文件超过大小上限 ({max_bytes} bytes)")

                content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip()
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise RuntimeError(f"下载内容超过大小上限 ({max_bytes} bytes)")
                return bytes(buf), content_type, current_url

    raise RuntimeError("重定向次数过多")


def has_path_traversal(path_str: str) -> bool:
    """
    检测对象路径或文件名中是否包含危险的路径穿越段（..）或空字节。
    """
    raw = str(path_str or "")
    if "\x00" in raw:
        return True
    normalized = raw.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    return any(part == ".." for part in parts)


def is_allowed_extension(ext: str, allowed_exts: Iterable[str] = ALLOWED_DOCUMENT_EXTS) -> bool:
    """
    校验文件扩展名是否在白名单内。
    """
    normalized = (ext or "").strip().lower()
    return normalized in set(allowed_exts)


def get_cors_settings() -> tuple[list[str], str | None]:
    """
    解析 CORS 策略（平衡模式）：
    - 支持通过 CORS_ALLOW_ORIGINS（逗号分隔）显式配置来源白名单；
    - 默认放行本地常见开发端口与 B 站页面来源，并配合正则放行本地任意端口与 Chrome 扩展来源；
    - 避免使用无约束的 allow_origins=["*"] 导致任意公网恶意站点跨站读写本地服务。
    """
    raw = (os.getenv("CORS_ALLOW_ORIGINS", "") or "").strip()
    if raw:
        origins = [item.strip() for item in raw.split(",") if item.strip()]
        return origins, None

    default_origins = [
        "http://localhost",
        "http://localhost:80",
        "http://localhost:5173",
        "http://localhost:4173",
        "http://localhost:3000",
        "http://127.0.0.1",
        "http://127.0.0.1:80",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:4173",
        "http://127.0.0.1:3000",
    ]
    # 放行本机任意端口、Chrome 扩展及 B 站子域名（兼容插件直连场景）
    origin_regex = r"^((https?://(localhost|127\.0\.0\.1)(:\d+)?)|(chrome-extension://[a-z0-9]+)|(https://([a-z0-9-]+\.)?bilibili\.com))$"
    return default_origins, origin_regex


def get_api_auth_token() -> str:
    """
    读取可选的 API 鉴权令牌；为空时不启用强制鉴权（兼容本地单人零配置场景）。
    """
    return (os.getenv("API_AUTH_TOKEN", "") or "").strip()


def verify_api_token_value(provided_token: str | None) -> bool:
    """
    使用常量时间比对校验请求提供的 Token 是否匹配 API_AUTH_TOKEN。
    未配置 API_AUTH_TOKEN 时直接放行。
    """
    expected = get_api_auth_token()
    if not expected:
        return True
    candidate = (provided_token or "").strip()
    if not candidate:
        return False
    return secrets.compare_digest(candidate, expected)
