"""The guard for fetching URLs that come from outside: public addresses only.

Members, search results and models supply URLs that we fetch from inside the
cluster, where internal services answer. ``public_client`` allows ``http`` and
``https`` only, and only public addresses. The address is checked where the
connection is opened, and the connection goes to the address that was checked,
so every redirect hop is covered and a second DNS answer cannot swap it. TLS
and the ``Host`` header still use the URL's hostname.

Calls to our own services must not use it. It ignores proxy environment
variables: a proxy would resolve the name itself, out of reach of the check.

It also bounds what a reply can expand to. httpx expands each network chunk
whole, before any size cap sees it, so a tiny compressed reply can fill the
process. Replies are expanded here instead, a piece at a time, so the caller's
own cap stops them. Only gzip and deflate are asked for and accepted; brotli,
zstd and replies compressed more than once are refused.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import zlib
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import httpcore
import httpx

from smarter_dev.shared.media_reads import MAX_IMAGE_DOWNLOAD_BYTES

_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")


_EXPANDABLE = frozenset({"gzip", "x-gzip", "deflate", "br", "zstd"})
_EXPANDED_PIECE = 64 * 1024
# The largest cap any caller has: it stops a compressed reply for those with
# none of their own.
_MAX_EXPANDED_BYTES = MAX_IMAGE_DOWNLOAD_BYTES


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


class _ExpandedStream(httpx.AsyncByteStream):
    """A gzip or deflate body, expanded a bounded piece at a time."""

    def __init__(self, raw: httpx.AsyncByteStream, coding: str) -> None:
        self._raw = raw
        self._coding = coding

    async def __aiter__(self) -> AsyncIterator[bytes]:
        deflate = self._coding == "deflate"
        inflater = zlib.decompressobj(
            zlib.MAX_WBITS if deflate else zlib.MAX_WBITS | 16
        )
        first = True
        total = 0
        async for data in self._raw:
            # As httpx does: whatever follows the compressed body is ignored.
            while data and not inflater.eof:
                try:
                    piece = inflater.decompress(data, _EXPANDED_PIECE)
                except zlib.error as exc:
                    if not (deflate and first):
                        raise httpx.DecodingError(str(exc)) from exc
                    # Some servers send deflate without the zlib header.
                    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
                    first = False
                    continue
                first = False
                data = inflater.unconsumed_tail
                while piece:
                    yield piece
                    # Checked after the caller has had the piece, so a caller's
                    # own cap answers first.
                    total += len(piece)
                    if total > _MAX_EXPANDED_BYTES:
                        raise httpx.DecodingError("reply expands past the limit")
                    if len(piece) < _EXPANDED_PIECE or inflater.eof:
                        break
                    # zlib can hold more output than the input left shows.
                    piece = inflater.decompress(data, _EXPANDED_PIECE)
                    data = inflater.unconsumed_tail

    async def aclose(self) -> None:
        await self._raw.aclose()


async def _bound_body(request: httpx.Request, response: httpx.Response) -> None:
    """Make sure no part of ``response`` can expand or be buffered unbounded."""
    if response.has_redirect_location:
        # httpx reads a redirect's whole body before following it.
        await response.stream.aclose()
        response.stream = httpx.ByteStream(b"")
        response.headers.pop("content-encoding", None)
        response.headers.pop("content-length", None)
        return
    codings = [
        value.strip().lower()
        for value in response.headers.get_list("content-encoding", split_commas=True)
    ]
    # Codings httpx does not know are passed through as they are.
    codings = [coding for coding in codings if coding in _EXPANDABLE]
    if not codings:
        return
    if len(codings) > 1 or codings[0] in {"br", "zstd"}:
        await response.stream.aclose()
        raise httpx.DecodingError(
            "reply uses a compression that is not accepted", request=request
        )
    response.stream = _ExpandedStream(response.stream, codings[0])
    # Both describe the compressed body; left in, httpx would expand it again.
    del response.headers["content-encoding"]
    response.headers.pop("content-length", None)


class _PublicTransport(httpx.AsyncHTTPTransport):
    def __init__(self) -> None:
        # Building the TLS settings blocks the event loop: do it once, and give
        # the same ones to the pool httpx builds and the pool that replaces it.
        ssl_context = httpx.create_ssl_context()
        super().__init__(verify=ssl_context)
        # httpx has no option for the network backend, so the pool is replaced.
        # Its limits are httpx's defaults.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=_PublicBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Called once for each redirect hop.
        url = request.url
        _check_parts(url.scheme, url.host, bool(url.userinfo))
        request.headers["Accept-Encoding"] = "gzip, deflate"
        response = await super().handle_async_request(request)
        await _bound_body(request, response)
        return response


def public_client(**kwargs) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for URLs from outside. Takes its arguments,
    except ``transport``."""
    return httpx.AsyncClient(transport=_PublicTransport(), **kwargs)
