"""Discord voice message service."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import math
import re
import struct
import wave
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime

import aiohttp
from google import genai
from google.genai import types

from smarter_dev.bot.chat_sender import chat_token
from smarter_dev.bot.chat_sender import failures_logged
from smarter_dev.bot.services.base import APIClientProtocol
from smarter_dev.bot.services.base import BaseService
from smarter_dev.bot.services.base import CacheManagerProtocol
from smarter_dev.bot.services.media_client import MediaClient
from smarter_dev.bot.services.models import ServiceHealth
from smarter_dev.shared.config import Settings
from smarter_dev.shared.config import get_settings
from smarter_dev.shared.exception_logging import log_exception
from smarter_dev.shared.credentials import require_credential

DISCORD_API_BASE = "https://discord.com/api/v10"
VOICE_MESSAGE_FLAG = 8192
MARKDOWN_RE = re.compile(r"[*_`>#]")

# Used as the TTS prompt prefix when the agent doesn't specify its own.
# Gemini's TTS API follows natural-language stage directions like this.
DEFAULT_VOICE_INSTRUCTION = (
    "Say this in a warm, casual, peer-developer voice with natural pacing — "
    "like a senior dev chatting with a colleague, not a corporate announcer"
)


async def discord_request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    token: str,
    *,
    json: dict | None = None,
) -> dict:
    async with session.request(
        method,
        url,
        json=json,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        },
    ) as resp:
        text = await resp.text()
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"Discord error {resp.status}: {text}")
        return await resp.json()


async def send_voice_message(
    token: str,
    channel_id: int,
    ogg_bytes: bytes,
    duration: float,
    waveform: str,
    reply_to_message_id: int | None = None,
) -> None:
    file_size = len(ogg_bytes)

    async with aiohttp.ClientSession() as session:
        res = await discord_request(
            session,
            "POST",
            f"{DISCORD_API_BASE}/channels/{channel_id}/attachments",
            token,
            json={
                "files": [{
                    "filename": "voice-message.ogg",
                    "file_size": file_size,
                    "id": "0",
                }]
            },
        )
        attachment = res["attachments"][0]

        async with session.put(
            attachment["upload_url"],
            data=ogg_bytes,
            headers={"Content-Type": "audio/ogg"},
        ) as up:
            if up.status < 200 or up.status >= 300:
                raise RuntimeError(await up.text())

        message_payload = {
            "flags": VOICE_MESSAGE_FLAG,
            "attachments": [{
                "id": "0",
                "filename": "voice-message.ogg",
                "uploaded_filename": attachment["upload_filename"],
                "duration_secs": duration,
                "waveform": waveform,
            }],
        }
        if reply_to_message_id:
            message_payload["message_reference"] = {
                "channel_id": str(channel_id),
                "message_id": str(reply_to_message_id),
            }

        await discord_request(
            session,
            "POST",
            f"{DISCORD_API_BASE}/channels/{channel_id}/messages",
            token,
            json=message_payload,
        )


def build_wave_bytes(
    pcm: bytes,
    sample_rate: int,
    channels: int,
    sample_width: int,
) -> bytes:
    """Package raw PCM into an in-memory WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(sample_width)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm)
    return buffer.getvalue()


def pcm_duration_secs(
    pcm: bytes,
    sample_rate: int,
    channels: int,
    sample_width: int,
) -> float:
    bytes_per_second = sample_rate * channels * sample_width
    return len(pcm) / bytes_per_second


def waveform_from_pcm(
    pcm: bytes,
    sample_width: int,
    samples: int = 128,
) -> str:
    if not pcm:
        return base64.b64encode(bytes([0] * samples)).decode("ascii")

    frame_count = len(pcm) // sample_width
    amplitudes = struct.unpack(
        f"<{frame_count}h",
        pcm[: frame_count * sample_width],
    )
    bucket_size = max(1, math.ceil(frame_count / samples))
    waveform = []

    for offset in range(0, frame_count, bucket_size):
        bucket = amplitudes[offset : offset + bucket_size]
        if bucket:
            peak = max(abs(sample) for sample in bucket)
            waveform.append(min(255, round((peak / 32767) * 255)))

    waveform = waveform[:samples]
    if len(waveform) < samples:
        waveform.extend([0] * (samples - len(waveform)))

    return base64.b64encode(bytes(waveform)).decode("ascii")


@dataclass
class TTSUsage:
    """Token + model metadata for a single TTS call, used for cost tracking."""

    tokens_input: int = 0
    tokens_output: int = 0
    model_name: str = ""


@dataclass
class TTSResult:
    """PCM bytes from a TTS call, paired with its usage metadata.

    ``pcm`` is always raw little-endian PCM, never a WAV container. The format
    fields are set only when the response described its own format (a WAV
    header); ``None`` means "the configured ``voice_tts_*`` format".
    """

    pcm: bytes
    usage: TTSUsage
    sample_rate: int | None = None
    channels: int | None = None
    sample_width: int | None = None

    def audio_format(self, settings: Settings) -> tuple[int, int, int]:
        """(sample_rate, channels, sample_width) of ``pcm``."""
        return (
            self.sample_rate or settings.voice_tts_sample_rate,
            self.channels or settings.voice_tts_channels,
            self.sample_width or settings.voice_tts_sample_width,
        )


_WAV_MIME_TYPES = frozenset({"audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"})


def _l16_format(mime_type: str | None) -> dict[str, int]:
    """Format fields carried by an ``audio/L16;rate=24000;channels=1`` mime type.

    Returns only what the mime type states: ``sample_width`` 2 for L16 itself,
    and ``sample_rate`` / ``channels`` when a positive integer parameter is
    present. Anything else is left out so the configured value applies.
    """
    head, *params = (mime_type or "").split(";")
    if head.strip().lower() != "audio/l16":
        return {}
    found = {"sample_width": 2}
    for param in params:
        key, _, value = param.partition("=")
        field = {"rate": "sample_rate", "channels": "channels"}.get(key.strip().lower())
        value = value.strip()
        if field and value.isascii() and value.isdigit() and int(value) > 0:
            found[field] = int(value)
    return found


def _is_wav(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _unwrap_wav(data: bytes) -> tuple[bytes, int, int, int]:
    """Read PCM frames and (rate, channels, width) out of a WAV container.

    Only 16-bit PCM is accepted: ``waveform_from_pcm`` unpacks int16 samples,
    and anything else would be played back as noise.
    """
    try:
        with wave.open(io.BytesIO(data), "rb") as reader:
            channels = reader.getnchannels()
            width = reader.getsampwidth()
            rate = reader.getframerate()
            frames = reader.readframes(reader.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"TTS returned an unreadable WAV: {exc}") from exc
    if width != 2:
        raise ValueError(f"TTS returned {width * 8}-bit WAV audio; only 16-bit is supported")
    return frames, rate, channels, width


def get_gemini_client_for_tts(model_name: str | None = None):
    """Return a Gemini client and the bare TTS model id."""
    if model_name is None:
        model_name = get_settings().voice_tts_model
    api_key = require_credential("gemini")
    if model_name.startswith("gemini/"):
        model_name = model_name.removeprefix("gemini/")
    return genai.Client(api_key=api_key), model_name


def generate_tts(
    transcript: str,
    model_name: str,
    voice_name: str,
    instruction: str | None = None,
) -> TTSResult:
    """Render speech via Gemini TTS, returning audio + usage metadata."""
    client, model = get_gemini_client_for_tts(model_name)
    prefix = (instruction or DEFAULT_VOICE_INSTRUCTION).strip().rstrip(":")
    prompt = f"{prefix}:\n{transcript}"
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice_name,
                    )
                )
            ),
        ),
    )

    part = response.candidates[0].content.parts[0]

    if not part.inline_data:
        raise ValueError(f"No audio returned: {response}")

    data = part.inline_data.data
    if isinstance(data, bytes):
        audio = data
    else:
        data += "=" * (-len(data) % 4)
        audio = base64.b64decode(data)

    usage = _extract_tts_usage(response, model)

    # Raw PCM is what generate_content returned for 2.5 Flash TTS. Newer models
    # may return a WAV container instead (their Interactions API does by
    # default); wrapping that again would play the RIFF header as a click.
    mime_raw = getattr(part.inline_data, "mime_type", None)
    mime = (mime_raw or "").split(";")[0].strip().lower()
    if _is_wav(audio):
        pcm, rate, channels, width = _unwrap_wav(audio)
        return TTSResult(
            pcm=pcm, usage=usage, sample_rate=rate, channels=channels, sample_width=width
        )
    if mime in _WAV_MIME_TYPES:
        raise ValueError(f"TTS reported {mime} but the audio has no WAV header")
    return TTSResult(pcm=audio, usage=usage, **_l16_format(mime_raw))


def generate_tts_pcm(
    transcript: str,
    model_name: str,
    voice_name: str,
    instruction: str | None = None,
) -> bytes:
    """Legacy entrypoint — returns just PCM bytes. Prefer ``generate_tts``."""
    return generate_tts(transcript, model_name, voice_name, instruction).pcm


def _extract_tts_usage(response, model_name: str) -> TTSUsage:
    """Read prompt/candidates token counts off a Gemini response."""
    tokens_input = 0
    tokens_output = 0
    meta = getattr(response, "usage_metadata", None)
    if meta is not None:
        tokens_input = int(getattr(meta, "prompt_token_count", 0) or 0)
        tokens_output = int(getattr(meta, "candidates_token_count", 0) or 0)
    return TTSUsage(
        tokens_input=tokens_input,
        tokens_output=tokens_output,
        model_name=model_name,
    )


def clean_transcript_for_tts(text: str) -> str:
    text = MARKDOWN_RE.sub("", text)
    text = text.replace("–", "-").replace("—", "-")
    text = text.replace("$", " dollars ").replace("%", " percent ")
    lines = [line.strip(" -•\t") for line in text.splitlines()]
    return " ".join(line for line in lines if line).strip()


class VoiceService(BaseService):
    def __init__(
        self,
        api_client: APIClientProtocol,
        cache_manager: CacheManagerProtocol | None = None,
        settings: Settings | None = None,
        media_client: MediaClient | None = None,
    ):
        super().__init__(api_client, cache_manager, service_name="VoiceService")
        self._settings = settings or get_settings()
        self._media_client = media_client

    @property
    def media_client(self) -> MediaClient:
        """The media service client used to transcode voice messages."""
        if self._media_client is None:
            self._media_client = MediaClient.from_settings(self._settings)
        return self._media_client

    async def synthesize_and_send(
        self,
        bot,
        channel_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        instruction: str | None = None,
    ) -> TTSUsage:
        """Render + upload a voice message. Returns the TTS usage so callers
        can persist tokens/cost."""
        self._log_operation("synthesize_and_send", channel_id=channel_id)

        text = text.strip()
        if not text:
            raise ValueError("Cannot synthesize an empty voice response")
        text = clean_transcript_for_tts(text)[: self._settings.voice_max_input_chars]
        token = getattr(bot, "_token", None) or getattr(bot, "token", None)
        if not token:
            token = self._settings.discord_bot_token
        # Before the paid speech call: without a token there is nothing to send.
        token = chat_token(token, channel_id, "voice")

        try:
            tts_result = await asyncio.to_thread(
                generate_tts,
                text,
                self._settings.voice_tts_model,
                self._settings.voice_tts_voice,
                instruction,
            )
        except Exception:
            log_exception(
                self._logger, "TTS generation failed, retrying shorter text", level=logging.WARNING
            )
            tts_result = await asyncio.to_thread(
                generate_tts,
                text[:400],
                self._settings.voice_tts_model,
                self._settings.voice_tts_voice,
                instruction,
            )
        pcm = tts_result.pcm
        usage = tts_result.usage

        sample_rate, channels, sample_width = tts_result.audio_format(self._settings)
        wav = build_wave_bytes(pcm, sample_rate, channels, sample_width)
        ogg_bytes = await self.media_client.transcode_wav_to_opus_ogg(
            wav,
            bitrate=self._settings.voice_opus_bitrate,
        )

        with failures_logged(channel_id, "voice"):
            await send_voice_message(
                token=str(token),
                channel_id=channel_id,
                ogg_bytes=ogg_bytes,
                duration=pcm_duration_secs(pcm, sample_rate, channels, sample_width),
                waveform=waveform_from_pcm(pcm, sample_width),
                reply_to_message_id=reply_to_message_id,
            )
        return usage

    async def health_check(self) -> ServiceHealth:
        try:
            _, model = get_gemini_client_for_tts(self._settings.voice_tts_model)
            await self.media_client.health()
            return ServiceHealth(
                service_name=self.service_name,
                is_healthy=True,
                last_check=datetime.now(UTC),
                details={
                    "tts_model": model,
                    "tts_voice": self._settings.voice_tts_voice,
                    "max_input_chars": self._settings.voice_max_input_chars,
                    "media_service_url": self.media_client.base_url,
                },
            )
        except Exception as e:
            return ServiceHealth(
                service_name=self.service_name,
                is_healthy=False,
                last_check=datetime.now(UTC),
                details={"error": str(e)},
            )


_voice_service: VoiceService | None = None


def initialize_voice_service() -> VoiceService:
    global _voice_service

    from smarter_dev.bot.services.api_client import APIClient

    settings = get_settings()

    _voice_service = VoiceService(
        api_client=APIClient(
            base_url=settings.api_base_url,
            api_key=settings.bot_api_key,
        ),
        settings=settings,
    )

    return _voice_service


def get_voice_service() -> VoiceService:
    global _voice_service

    if _voice_service is None:
        _voice_service = initialize_voice_service()

    return _voice_service
