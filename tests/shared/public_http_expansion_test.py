"""A compressed reply cannot expand past a caller's cap before the cap sees it.

Real fetch code against a local server; DNS and routing are faked as in
``public_http_test``.
"""

from __future__ import annotations

import gzip
import random
import ssl
import threading
import zlib
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import brotli
import httpcore
import httpx
import pytest
from httpcore._backends.anyio import AnyIOStream

from smarter_dev.bot.moderation_coordinator import classifier
from smarter_dev.shared import public_http
from tests.shared.public_http_test import FETCHERS
from tests.shared.public_http_test import PUBLIC
from tests.shared.public_http_test import _blog
from tests.shared.public_http_test import _bot
from tests.shared.public_http_test import _worker
from tests.shared.public_http_test import connects  # noqa: F401 - fixture
from tests.shared.public_http_test import dns  # noqa: F401 - fixture

# Several network chunks in, several expanded pieces out.
TEXT = random.Random(607).randbytes(200_000) + b"abc" * 400_000


def _raw_deflate(data: bytes) -> bytes:
    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return packer.compress(data) + packer.flush()


@pytest.fixture
def web(dns):  # noqa: F811 - the imported fixture
    """``web.reply(body, *codings)`` sets what ``web.url`` answers."""
    state = SimpleNamespace(status=200, headers=[], body=b"", asked=[])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.asked.append(self.headers["Accept-Encoding"])
            redirect = self.path == "/redirect"
            self.send_response(302 if redirect else state.status)
            if redirect:
                # A body that is declared and never sent: reading it fails.
                self.send_header("Location", "/page")
                self.send_header("Content-Encoding", "br")
                self.send_header("Content-Length", str(10**9))
                self.end_headers()
                self.close_connection = True
                return
            for name, value in state.headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(state.body)))
            self.end_headers()
            try:
                self.wfile.write(state.body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client stopped reading

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    dns["site.test"] = [[PUBLIC]]
    dns["cdn.discordapp.com"] = [[PUBLIC]]

    def reply(body, *codings):
        state.body = body
        state.headers = [("Content-Encoding", coding) for coding in codings]

    state.reply = reply
    state.port = httpd.server_port
    state.url = f"http://site.test:{httpd.server_port}/page"
    yield state
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def moderation(web, monkeypatch, connects):  # noqa: F811
    """``fetch_image`` against ``web``, with the TLS handshake left out."""
    routed = httpcore.AnyIOBackend.connect_tcp

    async def connect_tcp(self, host, port, **kwargs):
        return await routed(self, host, web.port, **kwargs)

    async def start_tls(self, *args, **kwargs):
        return self

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
    monkeypatch.setattr(AnyIOStream, "start_tls", start_tls)
    return "https://cdn.discordapp.com/attachments/1/2/a.png"


ORDINARY = {
    "plain": (TEXT, ()),
    "identity": (TEXT, ("identity",)),
    "gzip": (gzip.compress(TEXT), ("gzip",)),
    "x-gzip": (gzip.compress(TEXT), ("X-GZip",)),
    "deflate": (zlib.compress(TEXT), ("deflate",)),
    "raw deflate": (_raw_deflate(TEXT), ("deflate",)),
    "identity then gzip": (gzip.compress(TEXT), ("identity, gzip",)),
    "trailing bytes": (gzip.compress(TEXT) + b"junk", ("gzip",)),
    # httpx passes on what it does not know, and so do we.
    "unknown coding": (TEXT, ("utf-8",)),
}


@pytest.mark.parametrize("fetch", FETCHERS)
@pytest.mark.parametrize("name", ORDINARY)
async def test_an_ordinary_reply_arrives_whole(web, connects, fetch, name):  # noqa: F811
    body, codings = ORDINARY[name]
    web.reply(body, *codings)

    assert await fetch(web.url) == TEXT
    assert web.asked == ["gzip, deflate"]


@pytest.mark.parametrize("fetch", [_bot, _worker])
async def test_output_zlib_holds_back_is_not_lost(web, connects, fetch):  # noqa: F811
    # All input is consumed while one byte of output is still inside zlib.
    web.reply(_raw_deflate(bytes(64 * 1024 + 1)), "deflate")

    assert await fetch(web.url) == bytes(64 * 1024 + 1)


@pytest.mark.parametrize("name", ORDINARY)
async def test_an_ordinary_image_arrives_whole(web, moderation, name):
    body, codings = ORDINARY[name]
    web.reply(body, *codings)

    assert await classifier.fetch_image(moderation, len(TEXT)) == TEXT


REFUSED = {
    "brotli": (brotli.compress(b"hello"), ("br",)),
    "gzip called brotli": (gzip.compress(b"hello"), ("br",)),
    "zstd": (b"hello", ("zstd",)),
    "double gzip": (gzip.compress(gzip.compress(b"hello")), ("gzip, gzip",)),
    "two headers": (gzip.compress(gzip.compress(b"hello")), ("gzip", "gzip")),
    "mixed": (b"hello", ("deflate, br",)),
}


@pytest.mark.parametrize("name", REFUSED)
@pytest.mark.parametrize("fetch", [_bot, _worker])
async def test_a_refused_coding_fails_the_fetch(web, connects, fetch, name):  # noqa: F811
    body, codings = REFUSED[name]
    web.reply(body, *codings)

    assert await fetch(web.url) is None


@pytest.mark.parametrize("name", REFUSED)
async def test_a_refused_coding_is_an_http_error(web, connects, moderation, name):  # noqa: F811
    body, codings = REFUSED[name]
    web.reply(body, *codings)

    with pytest.raises(httpx.DecodingError):
        await _blog(web.url)
    with pytest.raises(httpx.DecodingError):
        await classifier.fetch_image(moderation, 1000)
    image = SimpleNamespace(size=None, url=moderation)
    assert await classifier._load_one(image, classifier.fetch_image) is None


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
@pytest.mark.parametrize("fetch", [_bot, _worker])
async def test_damaged_data_fails_the_fetch(web, connects, fetch, coding):  # noqa: F811
    web.reply(b"not compressed at all", coding)

    assert await fetch(web.url) is None


async def test_a_moderation_image_over_its_limit_is_still_too_large(web, moderation):
    web.reply(gzip.compress(bytes(8_000_000)), "gzip")

    with pytest.raises(classifier.ImageTooLarge):
        await classifier.fetch_image(moderation, 1000)


async def test_a_caller_with_no_cap_is_stopped(web, connects, monkeypatch):  # noqa: F811
    monkeypatch.setattr(public_http, "_MAX_EXPANDED_BYTES", 1_000_000)
    web.reply(gzip.compress(bytes(8_000_000)), "gzip")

    with pytest.raises(httpx.DecodingError):
        await _blog(web.url)


async def test_the_body_is_expanded_in_bounded_pieces(web, connects):  # noqa: F811
    web.reply(gzip.compress(bytes(8_000_000)), "gzip")
    sizes = []

    async with public_http.public_client() as client:
        async with client.stream("GET", web.url) as response:
            async for chunk in response.aiter_bytes():
                sizes.append(len(chunk))

    assert sum(sizes) == 8_000_000
    assert max(sizes) == 64 * 1024


@pytest.mark.parametrize("fetch", FETCHERS)
async def test_a_redirect_body_is_never_read(web, connects, fetch):  # noqa: F811
    web.reply(b"hello")

    assert await fetch(f"http://site.test:{web.port}/redirect") == b"hello"


def test_a_client_builds_its_tls_settings_once(monkeypatch):
    built = []
    real = ssl.create_default_context

    def create_default_context(*args, **kwargs):
        built.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", create_default_context)
    public_http.public_client()

    assert len(built) == 1
