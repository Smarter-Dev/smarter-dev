"""Tests for the OpenAI-backed ``image_generator.generate_image``.

The Images API is stubbed with a fake client; what these pin is the request we
send (model, size, quality, no ``moderation`` override), the bytes/mime we
return, and that every failure surfaces as ``ImageGenerationError`` with a
reason that never quotes the prompt.
"""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace

import httpx
import openai
import pytest

import smarter_dev.bot.agents.image_generator as ig

PNG = b"\x89PNG\r\n\x1a\nfake"


class _FakeImages:
    def __init__(self, *, response=None, error=None):
        self.response = response
        self.error = error
        self.calls: list[dict] = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def _response(b64: str | None = None, *, data=True):
    item = SimpleNamespace(b64_json=b64 if b64 is not None else base64.b64encode(PNG).decode())
    return SimpleNamespace(
        data=[item] if data else [],
        usage=SimpleNamespace(input_tokens=700, output_tokens=1584),
    )


def _status_error(status: int, body: dict | None) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://api.openai.com/v1/images/generations")
    response = httpx.Response(status, request=request, headers={"x-request-id": "req_1"})
    return openai.APIStatusError("provider said: SECRET PROMPT WORDS", response=response, body=body)


@pytest.fixture
def images(monkeypatch):
    fake = _FakeImages(response=_response())
    monkeypatch.setattr(ig, "_get_client", lambda: SimpleNamespace(images=fake))
    monkeypatch.delenv(ig.MODEL_ENV_VAR, raising=False)
    return fake


async def test_returns_decoded_bytes_and_mime(images):
    data, mime = await ig.generate_image("a binary tree")

    assert data == PNG
    assert mime == "image/png"


async def test_request_shape_leaves_moderation_at_its_default(images):
    await ig.generate_image("a binary tree")

    (call,) = images.calls
    assert call["model"] == "gpt-image-2.6-sunburst"
    assert call["size"] == "1536x1024"
    assert call["quality"] == "medium"
    assert call["output_format"] == "png"
    assert call["n"] == 1
    assert "moderation" not in call
    assert call["prompt"] == ig.STYLE_PREAMBLE + "a binary tree"


async def test_model_override_env(images, monkeypatch):
    monkeypatch.setenv(ig.MODEL_ENV_VAR, "gpt-image-2.6-flare")

    await ig.generate_image("x")

    assert images.calls[0]["model"] == "gpt-image-2.6-flare"


async def test_preamble_can_be_swapped_per_image_kind(images):
    await ig.generate_image("a sketch", preamble="Hand-drawn style.\n")

    assert images.calls[0]["prompt"] == "Hand-drawn style.\na sketch"


async def test_logs_prompt_size_not_words(images, caplog):
    caplog.set_level(logging.INFO, logger=ig.logger.name)

    await ig.generate_image("distinctive-secret-words")

    assert "distinctive-secret-words" not in caplog.text
    assert "prompt_chars=24" in caplog.text


async def test_moderation_block_becomes_a_relayable_error(images):
    body = {
        "type": "image_generation_user_error",
        "code": "moderation_blocked",
        "message": "provider said: SECRET PROMPT WORDS",
        "moderation_details": {"moderation_stage": "input", "categories": ["violence"]},
    }
    images.error = _status_error(400, body)

    with pytest.raises(ig.ImageGenerationError) as exc:
        await ig.generate_image("x")

    assert "blocked the prompt" in str(exc.value)
    assert "violence" in str(exc.value)
    assert "SECRET PROMPT WORDS" not in str(exc.value)


async def test_moderation_block_without_details(images):
    images.error = _status_error(400, {"code": "moderation_blocked"})

    with pytest.raises(ig.ImageGenerationError) as exc:
        await ig.generate_image("x")

    assert "safety filter blocked the request" in str(exc.value)


@pytest.mark.parametrize("status", [401, 429, 500, 503])
async def test_provider_failures_become_image_errors(images, status):
    images.error = _status_error(status, {"message": "SECRET PROMPT WORDS"})

    with pytest.raises(ig.ImageGenerationError) as exc:
        await ig.generate_image("x")

    assert f"HTTP {status}" in str(exc.value)
    assert "SECRET PROMPT WORDS" not in str(exc.value)


async def test_other_bad_request_names_the_code(images):
    images.error = _status_error(400, {"code": "invalid_value", "message": "SECRET PROMPT WORDS"})

    with pytest.raises(ig.ImageGenerationError) as exc:
        await ig.generate_image("x")

    assert "invalid_value" in str(exc.value)
    assert "SECRET PROMPT WORDS" not in str(exc.value)


async def test_connection_error_becomes_image_error(images):
    request = httpx.Request("POST", "https://api.openai.com/v1/images/generations")
    images.error = openai.APIConnectionError(request=request)

    with pytest.raises(ig.ImageGenerationError, match="could not be reached"):
        await ig.generate_image("x")


@pytest.mark.parametrize("response", [_response(data=False), _response(b64="")])
async def test_empty_response_is_an_error(images, response):
    images.response = response

    with pytest.raises(ig.ImageGenerationError, match="no image data"):
        await ig.generate_image("x")


async def test_undecodable_data_is_an_error(images):
    images.response = _response(b64="not base64 !!!")

    with pytest.raises(ig.ImageGenerationError, match="unreadable"):
        await ig.generate_image("x")


def test_client_is_built_with_one_retry_and_a_bounded_timeout(monkeypatch):
    seen = {}

    class _Client:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(ig, "AsyncOpenAI", _Client)
    monkeypatch.setattr(ig, "require_credential", lambda name: "key")
    monkeypatch.setattr(ig, "_client", None)

    ig._get_client()

    assert seen["max_retries"] == 1
    assert seen["timeout"] == 100.0
    monkeypatch.setattr(ig, "_client", None)


@pytest.mark.parametrize("body", ["<html>gateway</html>", None, {"data": []}])
async def test_a_200_that_is_not_json_is_an_image_error(images, body):
    images.response = body

    with pytest.raises(ig.ImageGenerationError):
        await ig.generate_image("x")
