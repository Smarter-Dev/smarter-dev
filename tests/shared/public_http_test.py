"""The public-address guard, through the real fetch code and a local server.

DNS answers are faked at ``socket.getaddrinfo``. The one made-up "internet"
address, ``PUBLIC``, is routed to the local server below the guard, after it
has chosen where to connect; every check before that is the real one.
"""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import httpcore
import httpx
import pytest

from smarter_dev.bot.moderation_coordinator import classifier
from smarter_dev.bot.utils import web_fetch
from smarter_dev.shared import public_http
from smarter_dev.web import media_read
from smarter_dev.web.blogging_agent.cache import PipelineCache

PUBLIC = "93.184.216.34"
PRIVATE = "10.0.0.7"


@pytest.fixture
def server():
    """A local server: ``/redirect?<url>`` redirects, anything else is text."""
    hits: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.headers["Host"], self.path))
            path, _, target = self.path.partition("?")
            if path == "/redirect":
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(b"hello")

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    httpd.hits = hits
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def dns(monkeypatch):
    """``name -> [answer, ...]``; each lookup takes the next, the last repeats.
    An answer is a list of addresses."""
    names: dict[str, list[list[str]]] = {}
    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in names:
            return real(host, port, *args, **kwargs)
        answers = names[name]
        addresses = answers.pop(0) if len(answers) > 1 else answers[0]
        return [info for a in addresses for info in real(a, port, *args, **kwargs)]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return names


@pytest.fixture
def connects(monkeypatch):
    """Where the guard asked to connect; ``PUBLIC`` reaches the local server."""
    asked: list[str] = []
    real = httpcore.AnyIOBackend.connect_tcp

    async def connect_tcp(self, host, port, **kwargs):
        asked.append(host)
        return await real(self, "127.0.0.1" if host == PUBLIC else host, port, **kwargs)

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
    return asked


async def _bot(url):
    result = await web_fetch.fetch_bytes(url)
    return result and result[0]


async def _worker(url):
    result = await media_read._fetch_bytes(url)
    return result and result[0]


async def _blog(url):
    cache = PipelineCache(run_id="test")
    try:
        return (await cache.http_client.get(url)).content
    except public_http.UnsafeUrlError:
        return None
    finally:
        await cache.aclose()


FETCHERS = [_bot, _worker, _blog]


@pytest.mark.parametrize("fetch", FETCHERS)
async def test_a_public_fetch_works_and_keeps_the_host_name(
    server, dns, connects, fetch
):
    dns["site.test"] = [[PUBLIC]]
    url = f"http://site.test:{server.server_port}/page"

    assert await fetch(url) == b"hello"
    assert connects == [PUBLIC]
    assert server.hits == [(f"site.test:{server.server_port}", "/page")]


@pytest.mark.parametrize("fetch", FETCHERS)
@pytest.mark.parametrize(
    "host", ["127.0.0.1", "[::1]", "[::ffff:127.0.0.1]", "2130706433", "127.1"]
)
async def test_a_direct_private_address_is_never_connected_to(
    server, connects, fetch, host
):
    assert await fetch(f"http://{host}:{server.server_port}/secret") is None
    assert connects == []
    assert server.hits == []


@pytest.mark.parametrize("fetch", FETCHERS)
async def test_a_name_resolving_to_a_private_address_is_refused(
    server, dns, connects, fetch
):
    # One private address among public ones is enough to refuse the name.
    dns["inside.test"] = [[PUBLIC, "127.0.0.1"]]

    assert await fetch(f"http://inside.test:{server.server_port}/secret") is None
    assert connects == []
    assert server.hits == []


@pytest.mark.parametrize("fetch", FETCHERS)
@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1:{port}/secret",
        "http://inside.test:{port}/secret",
        "http://user:pass@site.test:{port}/secret",
        "ftp://site.test/secret",
    ],
)
async def test_a_redirect_is_checked_like_the_first_url(
    server, dns, connects, fetch, target
):
    dns["site.test"] = [[PUBLIC]]
    dns["inside.test"] = [["127.0.0.1"]]
    port = server.server_port
    url = f"http://site.test:{port}/redirect?{target.format(port=port)}"

    assert await fetch(url) is None
    assert connects == [PUBLIC]
    assert [path.partition("?")[0] for _, path in server.hits] == ["/redirect"]


@pytest.mark.parametrize("fetch", FETCHERS)
async def test_the_connection_goes_to_the_address_that_was_checked(
    server, dns, connects, fetch
):
    # A second lookup would answer with loopback; there must not be one.
    dns["rebind.test"] = [[PUBLIC], ["127.0.0.1"]]

    assert await fetch(f"http://rebind.test:{server.server_port}/page") == b"hello"
    assert connects == [PUBLIC]


async def test_dns_changing_after_a_check_is_caught_at_connection(
    server, dns, connects
):
    dns["rebind.test"] = [[PUBLIC], ["127.0.0.1"]]
    url = f"http://rebind.test:{server.server_port}/secret"

    assert await public_http.validate_public_url(url) == url
    assert await web_fetch.fetch_bytes(url) is None
    assert connects == []
    assert server.hits == []


async def test_a_dead_address_gives_way_to_the_next(server, dns, monkeypatch):
    dns["two.test"] = [["93.184.216.1", PUBLIC]]
    real = httpcore.AnyIOBackend.connect_tcp

    async def connect_tcp(self, host, port, **kwargs):
        if host != PUBLIC:
            raise httpcore.ConnectError("unreachable")
        return await real(self, "127.0.0.1", port, **kwargs)

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)

    assert await _bot(f"http://two.test:{server.server_port}/page") == b"hello"


async def test_an_environment_proxy_is_not_used(server, monkeypatch, dns, connects):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    dns["site.test"] = [[PUBLIC]]

    assert await _bot(f"http://site.test:{server.server_port}/page") == b"hello"


async def test_an_https_connection_verifies_the_host_name(dns, connects, monkeypatch):
    """The socket goes to the address; TLS is still for the name."""
    dns["site.test"] = [[PUBLIC]]
    seen = {}

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        seen.update(
            name=server_hostname,
            checks=(ssl_context.check_hostname, ssl_context.verify_mode.name),
        )
        raise httpcore.ConnectError("stop here")

    class Stream(httpcore.AsyncNetworkStream):
        async def aclose(self):
            pass

    Stream.start_tls = start_tls

    async def connect_tcp(self, host, port, **kwargs):
        return Stream()

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)

    with pytest.raises(httpx.ConnectError):
        async with public_http.public_client() as client:
            await client.get("https://site.test/")
    assert seen == {"name": "site.test", "checks": (True, "CERT_REQUIRED")}


async def test_the_moderation_image_fetch_is_guarded(dns, connects):
    dns["cdn.discordapp.com"] = [[PRIVATE]]

    with pytest.raises(public_http.UnsafeUrlError):
        await classifier.fetch_image(
            "https://cdn.discordapp.com/attachments/1/2/a.png", 1000
        )
    assert connects == []


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "10.0.0.1",
        "100.64.0.1",
        "100.127.255.254",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "224.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::ffff:10.0.0.1",
        "::ffff:100.64.0.1",
        "64:ff9b::a00:1",
        "2002:a00:1::1",
        "fc00::1",
        "fe80::1",
        "ff02::1",
    ],
)
def test_not_public(address):
    assert public_http.is_public_address(address) is False


@pytest.mark.parametrize(
    "address",
    [PUBLIC, "8.8.8.8", "100.128.0.1", "::ffff:8.8.8.8", "2606:4700:4700::1111"],
)
def test_public(address):
    assert public_http.is_public_address(address) is True


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://localhost/",
        "http://printer.local/",
        "http://user@8.8.8.8/",
        "http://100.64.0.1/",
        "http://[::ffff:169.254.169.254]/",
    ],
)
async def test_validate_public_url_refuses(url):
    with pytest.raises(public_http.UnsafeUrlError):
        await public_http.validate_public_url(url)
