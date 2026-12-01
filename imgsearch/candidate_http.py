"""为来自搜图结果的外部地址建立受限 HTTP 连接。"""

import asyncio
import ipaddress
import re
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from .clients.common import web_url

_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 20
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")
_IPV6_TRANSLATION = tuple(map(ipaddress.IPv6Network, ("64:ff9b::/96", "64:ff9b:1::/48")))


class CandidateDestinationError(ValueError):
    """拒绝原因只含固定标记，供日志使用。"""


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        # 系统解析器和代理可能也把其他形式的 IPv4 数字地址当作字面量。
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id or address.sixtofour or address.teredo or any(address in n for n in _IPV6_TRANSLATION):
            return False
        address = address.ipv4_mapped or address
    return address.is_global and not address.is_multicast and not address.is_reserved


async def _connection_targets(url: httpx.URL, proxy: str | None) -> list[httpx.URL]:
    host = url.raw_host.decode("ascii").lower().rstrip(".")
    literal = _ip_literal(host)
    if literal is not None:
        if not _is_public(literal):
            raise CandidateDestinationError("non_public_ip")
        return [url if proxy else url.copy_with(host=str(literal))]
    if "." not in host or host.endswith(_LOCAL_SUFFIXES) or not all(
        _DNS_LABEL.fullmatch(label) for label in host.split(".")
    ):
        raise CandidateDestinationError("non_public_host")

    # 保留显式代理的原始域名路由。代理负责其自身的 DNS 解析和出口策略。
    if proxy:
        return [url]
    try:
        port = url.port or (443 if url.scheme == "https" else 80)
        addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        resolved = tuple(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in addresses))
    except (OSError, ValueError):
        raise CandidateDestinationError("dns_failure") from None
    if not resolved or not all(_is_public(address) for address in resolved):
        raise CandidateDestinationError("non_public_dns")
    return [url.copy_with(host=str(address)) for address in resolved]


@asynccontextmanager
async def stream_candidate(url: str, proxy: str | None) -> AsyncIterator[httpx.Response]:
    cookies = httpx.Cookies()
    for hop in range(_MAX_REDIRECTS + 1):
        if not (target := web_url(url)):
            raise CandidateDestinationError("invalid_url")
        logical_url = httpx.URL(target)
        locations = await _connection_targets(logical_url, proxy)
        last_connect_error = None
        for dial_url in locations:
            # 每跳单独建连，避免不同域名恰好解析到同一 IP 时复用错误的 TLS 会话。
            async with httpx.AsyncClient(
                proxy=proxy, timeout=httpx.Timeout(None, connect=4), trust_env=False,
                follow_redirects=False,
            ) as client:
                request = client.build_request("GET", logical_url)
                cookies.set_cookie_header(request)
                if dial_url != logical_url:
                    request.url = dial_url
                    request.extensions["sni_hostname"] = logical_url.raw_host.decode("ascii")
                try:
                    response = await client.send(request, stream=True)
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_connect_error = exc
                    continue
                try:
                    # 重定向及相对 og:image 都以逻辑 URL 为准。
                    response.request.url = logical_url
                    cookies.extract_cookies(response)
                    location = response.headers.get("location")
                    if response.status_code not in _REDIRECTS or not location:
                        yield response
                        return
                    if hop == _MAX_REDIRECTS:
                        raise CandidateDestinationError("redirect_limit")
                    url = web_url(location, str(logical_url))
                    break
                finally:
                    await response.aclose()
        else:
            if last_connect_error is not None:
                raise last_connect_error
            raise CandidateDestinationError("dns_failure")
