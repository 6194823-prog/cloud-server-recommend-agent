"""URL 准入：官方域名白名单 + 防 SSRF。

设计文档 12 章要求两件事，缺一不可：
1. 只访问注册表里的官方域名。
2. 禁止用户直接控制抓取 URL（防 SSRF）。

第 2 点最容易被写成「取用户输入里的链接」——那样 `/v1/research` 就成了一个
能打内网的代理。这里的做法是：**用户永远不提供 URL**，URL 只能来自注册表；
本模块是最后一道闸，任何走到抓取器之前的地址都必须过 `assert_allowed`。
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

ALLOWED_SCHEMES = {"http", "https"}

# 主机名层面直接判死的：本机、内网元数据、容器编排内部域名
BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)
BLOCKED_HOSTS = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "169.254.169.254",
}

# 明显的登录/风控页，抓到了也不该当成价格页用
LOGIN_URL_MARKERS = ("/login", "/signin", "/passport", "/oauth", "/auth/")

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


class UrlRejected(ValueError):
    """URL 未通过准入检查。异常信息会直接展示给调用方，不包含任何密钥。"""


def normalize_url(url: str) -> str:
    """去用户信息、去 fragment、小写化 host，得到可比较的形式。"""
    if not isinstance(url, str) or not url.strip():
        raise UrlRejected("URL 为空")
    url = _CONTROL_CHARS.sub("", url.strip())
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UrlRejected(f"协议不允许：{scheme or '(空)'}")
    if parts.username or parts.password:
        raise UrlRejected("URL 不允许携带用户名密码")
    host = (parts.hostname or "").lower()
    if not host:
        raise UrlRejected("URL 缺少主机名")
    port = parts.port
    if port not in (None, 80, 443):
        # 非标准端口基本只出现在内网服务和跳板机上，一律拒
        raise UrlRejected(f"端口不允许：{port}")
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def host_of(url: str) -> str:
    return (urlsplit(normalize_url(url)).hostname or "").lower()


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _assert_public_host(host: str) -> None:
    if host in BLOCKED_HOSTS:
        raise UrlRejected(f"主机名被禁止：{host}")
    if host.endswith(BLOCKED_HOST_SUFFIXES):
        raise UrlRejected(f"主机名被禁止：{host}")
    if _is_ip_literal(host):
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise UrlRejected(f"禁止访问内网/保留地址：{host}")


def domain_matches(host: str, allowed_domain: str) -> bool:
    """精确匹配或子域匹配。`aliyun.com` 不放行 `aliyun.com.evil.cn`。"""
    allowed = allowed_domain.lower().strip().lstrip(".")
    if not _DOMAIN_RE.match(allowed):
        return False
    return host == allowed or host.endswith("." + allowed)


def assert_allowed(url: str, allowed_domains: tuple[str, ...] | list[str]) -> str:
    """通过则返回规范化 URL；不通过抛 UrlRejected。"""
    normalized = normalize_url(url)
    host = host_of(normalized)
    _assert_public_host(host)
    if not allowed_domains:
        raise UrlRejected("未提供官方域名白名单，拒绝抓取")
    if not any(domain_matches(host, domain) for domain in allowed_domains):
        raise UrlRejected(
            f"域名不在官方注册表内：{host}（允许：{', '.join(sorted(allowed_domains))}）"
        )
    return normalized


def looks_like_login_url(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in LOGIN_URL_MARKERS)


__all__ = [
    "UrlRejected",
    "assert_allowed",
    "domain_matches",
    "host_of",
    "looks_like_login_url",
    "normalize_url",
]
