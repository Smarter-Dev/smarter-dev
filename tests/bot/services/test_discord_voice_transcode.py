"""Voice messages transcode through the media service, not a local ffmpeg."""

from __future__ import annotations

import io
import wave
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest

from smarter_dev.bot.services import discord_voice
from smarter_dev.bot.services.discord_voice import TTSResult
from smarter_dev.bot.services.discord_voice import TTSUsage
from smarter_dev.bot.services.discord_voice import VoiceService
from smarter_dev.bot.services.discord_voice import build_wave_bytes
from smarter_dev.bot.services.media_client import MediaServiceUnavailableError
from smarter_dev.shared.config import Settings

PCM = b"\x01\x02" * 1200


def test_build_wave_bytes_produces_a_readable_wav_container():
    wav = build_wave_bytes(PCM, sample_rate=24000, channels=1, sample_width=2)

    assert wav.startswith(b"RIFF")
    with wave.open(io.BytesIO(wav), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2
        assert reader.getframerate() == 24000
        assert reader.readframes(reader.getnframes()) == PCM


def test_local_ffmpeg_helpers_are_gone():
    for removed in ("convert_wav_to_opus_ogg", "get_ffmpeg_exe", "write_wave_file"):
        assert not hasattr(discord_voice, removed)


def _voice_service(media_client) -> VoiceService:
    return VoiceService(
        api_client=MagicMock(),
        settings=Settings(
            media_service_url="http://media.test:8080",
            media_api_key="mk_test",
            voice_opus_bitrate="48k",
        ),
        media_client=media_client,
    )


async def test_synthesize_and_send_transcodes_through_the_media_service(monkeypatch):
    media_client = AsyncMock()
    media_client.transcode_wav_to_opus_ogg.return_value = b"OggS-audio"
    sent: list[dict] = []

    monkeypatch.setattr(
        discord_voice,
        "generate_tts",
        lambda *args, **kwargs: TTSResult(pcm=PCM, usage=TTSUsage(model_name="m")),
    )

    async def fake_send(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(discord_voice, "send_voice_message", fake_send)

    bot = MagicMock()
    bot._token = "bot-token"
    usage = await _voice_service(media_client).synthesize_and_send(
        bot, channel_id=7, text="hello there"
    )

    assert usage.model_name == "m"
    call = media_client.transcode_wav_to_opus_ogg.await_args
    assert call.args[0].startswith(b"RIFF")
    assert call.kwargs == {"bitrate": "48k"}
    assert sent[0]["ogg_bytes"] == b"OggS-audio"
    assert sent[0]["channel_id"] == 7


async def test_health_check_reports_the_media_service(monkeypatch):
    media_client = AsyncMock()
    media_client.health.return_value = {"status": "ok"}
    monkeypatch.setattr(
        discord_voice,
        "get_gemini_client_for_tts",
        lambda model: (MagicMock(), model),
    )

    health = await _voice_service(media_client).health_check()

    assert health.is_healthy is True
    media_client.health.assert_awaited_once()


async def test_health_check_fails_when_media_is_unreachable(monkeypatch):
    media_client = AsyncMock()
    media_client.health.side_effect = MediaServiceUnavailableError("down")
    monkeypatch.setattr(
        discord_voice,
        "get_gemini_client_for_tts",
        lambda model: (MagicMock(), model),
    )

    health = await _voice_service(media_client).health_check()

    assert health.is_healthy is False
    assert "down" in health.details["error"]


def test_voice_service_builds_a_media_client_from_settings_when_not_given():
    service = VoiceService(
        api_client=MagicMock(),
        settings=Settings(
            media_service_url="http://media.test:8080", media_api_key="mk_test"
        ),
    )

    assert service.media_client.base_url == "http://media.test:8080"


def test_voice_service_fails_fast_when_media_is_not_configured():
    service = VoiceService(
        api_client=MagicMock(),
        settings=Settings(media_service_url="", media_api_key=""),
    )

    with pytest.raises(ValueError):
        service.media_client


# --- generate_tts: raw PCM and WAV-container responses ----------------------


def _fake_gemini(monkeypatch, data, mime_type):
    part = MagicMock()
    part.inline_data.data = data
    part.inline_data.mime_type = mime_type
    response = MagicMock()
    response.candidates = [MagicMock(content=MagicMock(parts=[part]))]
    response.usage_metadata.prompt_token_count = 12
    response.usage_metadata.candidates_token_count = 250
    client = MagicMock()
    client.models.generate_content.return_value = response
    monkeypatch.setattr(
        discord_voice, "get_gemini_client_for_tts", lambda model: (client, "m")
    )


def test_generate_tts_raw_pcm_is_passed_through_untouched(monkeypatch):
    _fake_gemini(monkeypatch, PCM, "audio/L16;codec=pcm;rate=24000")

    result = discord_voice.generate_tts("hi", "m", "Kore")

    assert result.pcm == PCM
    assert (result.sample_rate, result.channels, result.sample_width) == (24000, None, 2)
    assert (result.usage.tokens_input, result.usage.tokens_output) == (12, 250)
    assert result.audio_format(Settings()) == (24000, 1, 2)


def test_generate_tts_decodes_base64_raw_pcm(monkeypatch):
    import base64

    _fake_gemini(monkeypatch, base64.b64encode(PCM).decode().rstrip("="), "audio/L16")

    assert discord_voice.generate_tts("hi", "m", "Kore").pcm == PCM


def test_generate_tts_unwraps_a_wav_container_instead_of_playing_its_header(monkeypatch):
    wav = build_wave_bytes(PCM, sample_rate=24000, channels=1, sample_width=2)
    _fake_gemini(monkeypatch, wav, "audio/wav")

    result = discord_voice.generate_tts("hi", "m", "Kore")

    assert result.pcm == PCM  # no RIFF header left in the samples
    assert result.audio_format(Settings()) == (24000, 1, 2)


def test_generate_tts_reads_the_real_format_from_the_wav_header(monkeypatch):
    wav = build_wave_bytes(PCM * 2, sample_rate=16000, channels=2, sample_width=2)
    _fake_gemini(monkeypatch, wav, "audio/wav")

    result = discord_voice.generate_tts("hi", "m", "Kore")

    assert result.pcm == PCM * 2
    assert result.audio_format(Settings()) == (16000, 2, 2)


def test_generate_tts_detects_wav_by_header_when_the_mime_type_is_missing(monkeypatch):
    wav = build_wave_bytes(PCM, sample_rate=24000, channels=1, sample_width=2)
    _fake_gemini(monkeypatch, wav, None)

    assert discord_voice.generate_tts("hi", "m", "Kore").pcm == PCM


def test_generate_tts_rejects_non_16_bit_wav(monkeypatch):
    wav = build_wave_bytes(b"\x01" * 800, sample_rate=24000, channels=1, sample_width=1)
    _fake_gemini(monkeypatch, wav, "audio/wav")

    with pytest.raises(ValueError, match="16-bit"):
        discord_voice.generate_tts("hi", "m", "Kore")


def test_generate_tts_rejects_a_wav_mime_type_without_a_header(monkeypatch):
    _fake_gemini(monkeypatch, PCM, "audio/wav")

    with pytest.raises(ValueError, match="no WAV header"):
        discord_voice.generate_tts("hi", "m", "Kore")


async def test_synthesize_and_send_uses_the_wav_headers_own_format(monkeypatch):
    media_client = AsyncMock()
    media_client.transcode_wav_to_opus_ogg.return_value = b"OggS-audio"
    sent: list[dict] = []
    pcm = b"\x01\x02" * 16000  # 1.0 s at 16 kHz mono
    monkeypatch.setattr(
        discord_voice,
        "generate_tts",
        lambda *a, **k: TTSResult(
            pcm=pcm,
            usage=TTSUsage(model_name="m"),
            sample_rate=16000,
            channels=1,
            sample_width=2,
        ),
    )

    async def fake_send(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(discord_voice, "send_voice_message", fake_send)
    bot = MagicMock()
    bot._token = "bot-token"

    await _voice_service(media_client).synthesize_and_send(bot, 7, "hello there")

    wav = media_client.transcode_wav_to_opus_ogg.await_args.args[0]
    with wave.open(io.BytesIO(wav), "rb") as reader:
        assert reader.getframerate() == 16000
    assert sent[0]["duration"] == pytest.approx(1.0)  # 24 kHz would say 0.67 s


@pytest.mark.parametrize(
    ("mime_type", "expected"),
    [
        ("audio/L16;codec=pcm;rate=16000", (16000, 1, 2)),
        ("AUDIO/l16; Rate=48000; Channels=2", (48000, 2, 2)),
        ("audio/L16", (24000, 1, 2)),  # no parameters: configured values
        ("audio/L16;rate=abc;channels=0", (24000, 1, 2)),  # unusable: configured
        (None, (24000, 1, 2)),
    ],
)
def test_generate_tts_raw_pcm_takes_its_format_from_the_mime_type(
    monkeypatch, mime_type, expected
):
    _fake_gemini(monkeypatch, PCM, mime_type)

    result = discord_voice.generate_tts("hi", "m", "Kore")

    assert result.pcm == PCM
    assert result.audio_format(Settings()) == expected
