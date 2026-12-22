"""Web fetch utilities used by the chat agent's `web_read` tool.

Pulled out of the legacy `agents/tools.py` so the helpers remain
test-importable while the old agent module gets rewritten.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse

import httpx

from smarter_dev.shared import pdf_text
from smarter_dev.shared.media_reads import MAX_DOWNLOAD_BYTES
from smarter_dev.shared.media_reads import SpooledImage
from smarter_dev.shared.media_reads import read_body
from smarter_dev.shared.public_http import public_client
from smarter_dev.shared.credentials import get_credential

logger = logging.getLogger(__name__)

USER_AGENT = "Smarter Dev Discord Bot - admin@smarter.dev"

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def is_youtube_url(url: str) -> bool:
    """Return True if the URL points at a YouTube video page."""
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    return hostname in ("www.youtube.com", "youtube.com", "youtu.be", "m.youtube.com")


async def fetch_via_jina(url: str) -> dict[str, str] | None:
    """Fetch a URL via Jina Reader, returning markdown content.

    Returns dict with keys ``title``, ``description``, ``content``, ``url``
    on success, or ``None`` on failure.
    """
    api_key = get_credential("jina") or ""
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"https://r.jina.ai/{url}", headers=headers)
            if resp.status_code != 200:
                logger.debug(
                    "Jina Reader returned %s for %s", resp.status_code, url_for_log(url)
                )
                return None
            data = resp.json().get("data", {})
            return {
                "title": data.get("title", ""),
                "description": data.get("description", ""),
                "content": data.get("content", ""),
                "url": data.get("url", url),
            }
    except Exception as e:
        logger.debug("Jina Reader failed for %s: %s", url_for_log(url), type(e).__name__)
        return None


async def fetch_youtube_metadata(url: str) -> dict[str, str]:
    """Fetch YouTube video metadata via Jina Reader + oEmbed.

    Returns a dict with optional ``title``, ``author``, ``description`` keys.
    """
    metadata: dict[str, str] = {}
    try:
        jina_data = await fetch_via_jina(url)
        if jina_data:
            if jina_data["title"]:
                metadata["title"] = jina_data["title"]
            if jina_data["description"]:
                metadata["description"] = jina_data["description"]

        async with httpx.AsyncClient(timeout=10.0) as client:
            oembed_url = f"https://www.youtube.com/oembed?url={url}&format=json"
            resp = await client.get(oembed_url)
            if resp.status_code == 200:
                data = resp.json()
                metadata["author"] = data.get("author_name", "")
                if "title" not in metadata and data.get("title"):
                    metadata["title"] = data["title"]
    except Exception as e:
        logger.debug("Could not fetch YouTube metadata for %s: %s", url, type(e).__name__)
    return metadata


async def fetch_pdf_text(url: str, max_chars: int = 20_000) -> str | None:
    """Download a PDF and extract plain text via pdfplumber.

    Returns the extracted text (truncated to ``max_chars``) or ``None`` on
    failure, including a PDF over ``MAX_DOWNLOAD_BYTES`` or one too complex to
    parse within ``pdf_text``'s child-process budget.
    """
    fetched = await fetch_bytes(url)
    if fetched is None:
        return None
    path = pdf_text.spool(fetched[0])
    del fetched  # the child parses the file; don't hold the bytes as well
    try:
        return await pdf_text.pdf_text_from_file(path, max_chars)
    except Exception as e:
        logger.debug("PDF fetch failed for %s: %s", url_for_log(url), type(e).__name__)
        return None


_DISCORD_ATTACHMENT_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")


def is_discord_attachment_url(url: str) -> bool:
    """True for a Discord CDN attachment URL (signed, expiring)."""
    parsed = urlparse(url)
    return (parsed.hostname or "") in _DISCORD_ATTACHMENT_HOSTS and (
        parsed.path.startswith("/attachments/")
        or parsed.path.startswith("/ephemeral-attachments/")
    )


def url_for_log(url: str) -> str:
    """``url`` without its query or fragment. Discord's signed attachment
    URLs carry their access signature in the query, so logs never get it."""
    return url.split("?", 1)[0].split("#", 1)[0]


async def fetch_bytes(
    url: str,
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    total_timeout: float = 60.0,
    spill_images: bool = False,
    image_hint: bool = False,
) -> tuple[bytes | SpooledImage, str] | None:
    """Download raw bytes and content-type for a URL (images / audio / files).

    Returns ``(data, content_type)`` or ``None`` on failure, when the body
    exceeds ``max_bytes``, or when the whole download outlasts
    ``total_timeout`` seconds. ``content_type`` is the bare type without params
    (e.g. ``image/png``) and may be empty if the server omitted it.

    With ``spill_images``, an image (``image_hint`` from the URL, or an
    ``image/`` Content-Type) over ``max_bytes`` streams on to disk up to
    ``MAX_IMAGE_DOWNLOAD_BYTES`` and ``data`` is a ``SpooledImage``, which the
    caller must see deleted.
    """
    body = None
    try:
        async with asyncio.timeout(total_timeout), public_client(
            timeout=30.0, follow_redirects=True
        ) as client:
            async with client.stream(
                "GET", url, headers={"User-Agent": USER_AGENT}
            ) as resp:
                if resp.status_code != 200:
                    return None
                content_type = (
                    resp.headers.get("content-type", "").split(";")[0].strip()
                )
                # Streamed so an oversized body is abandoned at the cap rather
                # than held in memory whole.
                body = await read_body(
                    resp.aiter_bytes(),
                    resp.headers.get("content-length", ""),
                    max_bytes=max_bytes,
                    spill_image=spill_images
                    and (image_hint or content_type.startswith("image/")),
                )
                if body is None:
                    logger.debug(
                        "fetch_bytes: %s is over the download cap", url_for_log(url)
                    )
                    return None
                return body, content_type
    except BaseException as e:
        # Closing the stream or client, or the timeout's exit, can still fail
        # or be cancelled after read_body handed the spool over: it is ours.
        if isinstance(body, SpooledImage):
            body.discard()
        if not isinstance(e, Exception):
            raise
        logger.debug("fetch_bytes failed for %s: %s", url_for_log(url), type(e).__name__)
        return None


def strip_html(html: str) -> str:
    """Fallback HTML→text used only when Jina is unavailable."""
    cleaned = _SCRIPT_STYLE_RE.sub("", html)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


__all__ = [
    "USER_AGENT",
    "_HTML_TAG_RE",
    "_SCRIPT_STYLE_RE",
    "fetch_bytes",
    "fetch_pdf_text",
    "fetch_via_jina",
    "fetch_youtube_metadata",
    "is_discord_attachment_url",
    "is_youtube_url",
    "strip_html",
    "url_for_log",
]
