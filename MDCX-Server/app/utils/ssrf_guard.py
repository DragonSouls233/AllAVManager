"""SSRF 防护：校验外部 URL 是否指向内网 / 本地 / 云元数据地址。

背景（2026-12-22，来自 ref141-javinizer-go `trusted_media_cidrs`）：
  MDCX 有若干接受用户 URL 的接口（下载 /info、fanart 图片下载、face_crop
  源图、演员头像 URL 等）。若不加防护，攻击者可用 ``http://169.254.169.254``
  窃取云元数据凭据，或访问宿主机内网服务。

策略：
  1. 只允许 http/https；
  2. 拒绝 loopback / private / link-local / reserved / unspecified；
  3. 拒绝云元数据地址（169.254.169.254 等，已被 link-local 覆盖，显式列出便于审计）；
  4. trusted CIDR 白名单：TUN / fake-IP VPN 场景下，媒体域名可能解析为
     私网地址（如 198.18.0.0/15）。只有显式配置的网段才放行；
  5. DNS 解析后校验所有 IP（防 DNS rebinding 到私网）；
  6. 重定向复检由调用方在每次跳转后再次调用本模块。

注意：本模块只做“判断”，不做请求，便于单测与复用。
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
from typing import Optional
from urllib.parse import unquote, urlparse

logger = logging.getLogger(__name__)

# 受信任 CIDR：环境变量（逗号分隔），与 ref141 的 JAVINIZER_TRUSTED_MEDIA_CIDRS 对齐
_TRUSTED_CIDRS_ENV = "MDCX_TRUSTED_MEDIA_CIDRS"

# 云元数据 / 特殊地址（显式列出便于审计，部分已被 link-local 覆盖）
_BLOCKED_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
}


class SSRFError(Exception):
    """URL 被 SSRF 防护拒绝。

    注意：不要继承 ValueError —— 下方 IP 字面量解析用 ``except ValueError``
    判断“不是 IP”，若继承 ValueError 会把抛出的 SSRFError 一起吞掉，导致
    内网 IP 被误放行（2026-12-22 单测发现）。
    """


def _load_trusted_networks(extra: Optional[str] = None) -> list[ipaddress._BaseNetwork]:
    raw = os.getenv(_TRUSTED_CIDRS_ENV, "") or ""
    if extra:
        raw = f"{raw},{extra}"
    networks: list[ipaddress._BaseNetwork] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("忽略无效的受信任 CIDR: %s", part)
    return networks


def _is_trusted(ip: ipaddress._BaseAddress, networks: list[ipaddress._BaseNetwork]) -> bool:
    return any(ip in net for net in networks)


def _check_ip(ip_text: str, networks: list[ipaddress._BaseNetwork], host: str = "") -> None:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        raise SSRFError(f"无法解析 IP: {ip_text}")
    if _is_trusted(ip, networks):
        return
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_unspecified or ip.is_multicast:
        raise SSRFError(f"拒绝访问内网/本地地址: {host or ip_text} ({ip})")


def validate_url(url: str, *, allow_trusted: Optional[str] = None, resolve_dns: bool = True) -> str:
    """校验 URL 安全；不安全则抛 SSRFError，安全则返回规范化 URL。

    Args:
        url: 待校验 URL
        allow_trusted: 额外受信任 CIDR（逗号分隔），叠加环境变量
        resolve_dns: 是否解析 DNS 校验所有 IP（默认 True）
    """
    if not url or not isinstance(url, str):
        raise SSRFError("URL 为空")
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFError(f"不支持的协议: {scheme or '(空)'}")
    host = unquote(parsed.hostname or "").lower()
    if not host:
        raise SSRFError("URL 缺少主机名")
    # Scoped IPv6 请求地址（如 http://[fe80::1%25eth0]/）：先规范化 zone id，
    # 再按真实 IP 校验（参考 ref73-stash #7420 Scoped IPv6 Request Addresses）。
    if "%" in host:
        addr, zone = host.split("%", 1)
        if not re.fullmatch(r"[a-z0-9_.-]{1,16}", zone):
            raise SSRFError(f"非法的 IPv6 zone id: {zone!r}")
        host = addr
        if not host:
            raise SSRFError("URL 缺少 IPv6 地址")
    if host in _BLOCKED_HOSTS:
        raise SSRFError(f"拒绝访问云元数据主机: {host}")
    # 显式本地主机名（即便 resolve_dns=False 也拦截，避免绕过）
    if host in ("localhost", "localhost.localdomain", "ip6-localhost") or host.endswith(".localhost"):
        raise SSRFError(f"拒绝访问本地主机: {host}")

    networks = _load_trusted_networks(allow_trusted)

    # 直接是 IP 字面量
    try:
        ip = ipaddress.ip_address(host)
        _check_ip(host, networks, host)
        return url.strip()
    except ValueError:
        pass

    # 主机名：解析所有 A/AAAA 记录逐一校验
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise SSRFError(f"DNS 解析失败: {host} ({e})")
        seen: set[str] = set()
        for info in infos:
            ip_text = info[4][0]
            if ip_text in seen:
                continue
            seen.add(ip_text)
            _check_ip(ip_text, networks, host)
    return url.strip()


def is_safe_url(url: str, **kwargs) -> bool:
    """validate_url 的布尔封装，便于快速判断。"""
    try:
        validate_url(url, **kwargs)
        return True
    except SSRFError:
        return False
