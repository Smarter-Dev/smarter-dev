"""The guard for fetching URLs that come from outside: public addresses only.

Members, search results and models supply URLs that we fetch from inside the
cluster, where internal services answer. ``public_client`` allows ``http`` and
``https`` only, and only public addresses. The address is checked where the
connection is opened, and the connection goes to the address that was checked,
so every redirect hop is covered and a second DNS answer cannot swap it. TLS
and the ``Host`` header still use the URL's hostname.

Calls to our own services must not use it. It ignores proxy environment
variables: a proxy would resolve the name itself, out of reach of the check.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpcore
import httpx

_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")


class UnsafeUrlError(ValueError):
    pass


def is_public_address(value: str) -> bool:
    """Whether ``value`` is an IP address on the public internet."""
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public_address(str(ip.ipv4_mapped))
        # NAT64 and other prefixes outside global unicast, and 6to4, can
        # carry a private IPv4 address inside them.
        if ip not in _GLOBAL_UNICAST_V6 or ip.sixtofour is not None:
            return False
    # ``is_global`` is what excludes shared address space (100.64.0.0/10).
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _check_parts(scheme: str, host: str | None, has_credentials: bool) -> None:
    if scheme not in {"http", "https"}:
        raise UnsafeUrlError("only http and https URLs are supported")
    if not host or has_credentials:
        raise UnsafeUrlError("URL must have a public host and no credentials")
    host = host.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise UnsafeUrlError("private hosts are not supported")


async def _resolve_public(host: str, port: int) -> list[str]:
    """Every address of ``host``, IPv4 first; refused if any is not public."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise UnsafeUrlError("host resolves to a private or unsafe address")
    return sorted(addresses, key=lambda address: ":" in address)


async def validate_public_url(url: str) -> str:
    """Refuse a URL that ``public_client`` would refuse, without fetching it.

    For URLs handed to someone else to fetch (Jina Reader). A fetch of our own
    must go through ``public_client``: this lookup is not the connection's.
    """
    parsed = urlsplit((url or "").strip())
    _check_parts(
        parsed.scheme, parsed.hostname, bool(parsed.username or parsed.password)
    )
    try:
        await _resolve_public(parsed.hostname.rstrip("."), parsed.port or 443)
    except (OSError, UnicodeError) as exc:
        raise UnsafeUrlError("host could not be resolved") from exc
    return url


class _PublicBackend(httpcore.AsyncNetworkBackend):
    """Opens TCP connections to checked addresses, never to a name."""

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        try:
            async with asyncio.timeout(timeout):
                addresses = await _resolve_public(host, port)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout("DNS lookup timed out") from exc
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError("host could not be resolved") from exc
        for index, address in enumerate(addresses):
            # The time left is shared out, so a silent address cannot use it all.
            share = (
                None
                if deadline is None
                else max(deadline - loop.time(), 0) / (len(addresses) - index)
            )
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=share,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise UnsafeUrlError("unix sockets are not supported")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PublicTransport(httpx.AsyncHTTPTransport):
    def __init__(self) -> None:
        super().__init__()
        # httpx has no option for the network backend, so the pool is replaced.
        # Its limits are httpx's defaults.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=_PublicBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Called once for each redirect hop.
        url = request.url
        _check_parts(url.scheme, url.host, bool(url.userinfo))
        return await super().handle_async_request(request)


def public_client(**kwargs) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for URLs from outside. Takes its arguments,
    except ``transport``."""
    return httpx.AsyncClient(transport=_PublicTransport(), **kwargs)
