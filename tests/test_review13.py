"""Cycle 13: state after an await, probe language, joined MP3 streams (real ffmpeg)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
import shutil
import subprocess
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL as YURL

from custom_components.tonic_tts import config_flow
from custom_components.tonic_tts.api import Catalog, Engine, TonicError
from custom_components.tonic_tts.const import RETRY_INTERVAL
from custom_components.tonic_tts.tts import (
    _async_without_id3,
    _mp3_format,
    _mp3_silence,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import (
    ID3_TAG,
    OMNIVOICE_ENGINE,
    SUPERTONIC_ENGINE,
    URL,
    WAV,
    BackupTTS,
    mock_server,
    setup_entry,
)
from .test_config_flow import SPEAKER_FORM, _start_speaker_flow
from .test_tts import MP3, PAUSE, WITH_FALLBACK, _last_synthesis, _speak, _stream

TTS = "custom_components.tonic_tts.tts"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _ffmpeg(*args: str, data: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603
        [FFMPEG, "-hide_banner", "-v", "error", *args],
        input=data,
        capture_output=True,
        check=True,
    )


async def _chunks(data: bytes, size: int) -> AsyncGenerator[bytes]:
    for i in range(0, len(data), size):
        yield data[i : i + size]


# e1: the entry unloads while the recovery check awaits the server.
@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize("unload_in", ["voices", "synthesis"])
async def test_unload_during_recovery_check(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    unload_in: str,
) -> None:
    """No AttributeError on the gone runtime data, whichever await it follows."""
    mock_server(aioclient_mock)
    await setup_entry(hass, config_entry)
    mock_server(aioclient_mock, tts={"exc": TimeoutError()})
    assert await _speak(hass) == ("mp3", b"ID3backup")

    async def unload(*_a: object, **_k: object) -> tuple[str, bytes]:
        await hass.config_entries.async_unload(config_entry.entry_id)
        return "mp3", MP3

    async def voices_fail(*_a: object, **_k: object) -> dict[str, None]:
        await hass.config_entries.async_unload(config_entry.entry_id)
        raise config_flow.TonicError("down")

    target = "async_synthesize" if unload_in == "synthesis" else "async_get_voices"
    with patch(
        f"custom_components.tonic_tts.tts.{target}",
        unload if unload_in == "synthesis" else voices_fail,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert "AttributeError" not in caplog.text


async def test_subentry_flow_aborts_when_entry_unloads_during_probe(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """The speaker form's catalog read does not write to an unloaded entry."""
    await setup_entry(hass, config_entry)

    async def probe(*_a: object, **_k: object) -> Catalog:
        await hass.config_entries.async_unload(config_entry.entry_id)
        return Catalog({}, [])

    with patch.object(config_flow, "_async_probe", probe):
        result = await _start_speaker_flow(hass, config_entry)
    assert result["reason"] == "entry_not_loaded"


# e2: the speaker's own voice with a language its known engine does not speak.
@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_own_voice_unsupported_language(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """Narrator (lv) on a Supertonic voice: the check asks for en, so it can end."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    mock_server(
        server,
        engines=[SUPERTONIC_ENGINE, OMNIVOICE_ENGINE],
        voices={"M3": "supertonic"},
    )
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _last_synthesis(server)["lang"] == "en"


# e3: the converted fallback output starts with an ID3v2 tag.
@pytest.mark.parametrize("size", [1, 3, 9, 10, 11, 4096])
async def test_id3_stripped_whatever_the_chunking(size: int) -> None:
    """A tag split over chunks is dropped; frames and untagged audio pass."""
    for data, expected in ((ID3_TAG + MP3, MP3), (MP3, MP3), (b"ab", b"ab")):
        out = b"".join([c async for c in _async_without_id3(_chunks(data, size))])
        assert out == expected


@needs_ffmpeg
async def test_converted_fallback_joins_without_decoder_errors() -> None:
    """Server MP3 + pause + ffmpeg's own conversion decodes clean, as one stream."""
    tonic = _ffmpeg(
        *("-f", "lavfi", "-i", "sine=f=440:r=24000:d=1", "-ac", "1"),
        *("-c:a", "libmp3lame", "-b:a", "128k", "-write_xing", "0"),
        *("-id3v2_version", "0", "-f", "mp3", "pipe:1"),
    ).stdout
    wav = _ffmpeg(
        *("-f", "lavfi", "-i", "sine=f=880:d=1", "-ar", "22050", "-f", "wav", "pipe:1")
    ).stdout
    converted = _ffmpeg(
        *("-f", "wav", "-i", "pipe:0", "-f", "mp3", "-ar", "24000", "-ac", "1"),
        *("-b:a", "128k", "pipe:1"),
        data=wav,
    ).stdout
    assert converted.startswith(b"ID3")  # what ffmpeg really writes
    stripped = b"".join([c async for c in _async_without_id3(_chunks(converted, 700))])
    assert not stripped.startswith(b"ID3")
    joined = tonic + _mp3_silence(tonic, 0.3) + stripped
    decoded = _ffmpeg("-f", "mp3", "-i", "pipe:0", "-f", "s16le", "pipe:1", data=joined)
    assert decoded.stderr == b""
    # 1 s + 0.3 s + 1 s of 16-bit mono at 24 kHz.
    assert abs(len(decoded.stdout) / 2 / 24000 - 2.3) < 0.15


@needs_ffmpeg
@pytest.mark.parametrize(
    ("rate", "kbps", "channels"), [(24000, 64, 1), (44100, 128, 2)]
)
def test_format_skips_the_xing_frame(
    tmp_path: Path, rate: int, kbps: int, channels: int
) -> None:
    """Ffmpeg's Info frame (and ID3 tag) are not the stream's first audio frame."""
    # A file, not a pipe: only a seekable output gets the Info frame.
    out = tmp_path / "a.mp3"
    _ffmpeg(
        *("-y", "-f", "lavfi", "-i", f"sine=f=440:r={rate}:d=1", "-ac", str(channels)),
        *("-c:a", "libmp3lame", "-b:a", f"{kbps}k", str(out)),
    )
    mp3 = out.read_bytes()
    assert b"Info" in mp3[:300] or b"Xing" in mp3[:300]
    assert _mp3_format(mp3)[1:] == (kbps, rate, channels)  # type: ignore[index]


def test_unknown_catalog_assumes_no_engine() -> None:
    """The placeholder legacy engine is not a voice's engine when nothing is known."""
    assert Catalog.from_engines({"F1": "supertonic"}, None).known_engine("F1") is None
    assert Catalog.from_engines({"F1": "supertonic"}, []).known_engine("F1")


def test_unlisted_voice_engine_gets_slowest_budget() -> None:
    """A voice of no listed engine in a known catalog waits for the slowest engine."""
    engines = [
        Engine("supertonic", ["en"], 5, 1, 100),
        Engine("omnivoice", ["en"], 8, 8, 32),
    ]
    voices: dict[str, str | None] = dict.fromkeys(["my-clone"])
    slow = Catalog.from_engines({"o": "omnivoice"}, engines).synthesis_timeout(
        "o", 1200
    )
    assert slow > 45
    assert (
        Catalog.from_engines(voices, engines).synthesis_timeout("my-clone", 1200)
        == slow
    )
    assert Catalog.from_engines(voices, None).synthesis_timeout("my-clone", 1200) == 45
    assert Catalog.from_engines(voices, []).synthesis_timeout("my-clone", 1200) == 45


async def test_speaker_submit_after_unload_aborts(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """e2: the entry unloads while the speaker form is open."""
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    await hass.config_entries.async_unload(config_entry.entry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], SPEAKER_FORM
    )
    assert result["reason"] == "entry_not_loaded"


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_recovery_check_across_url_change(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """e1: the URL changes while the recovery check waits; the new setup keeps its own catalog."""
    mock_server(
        aioclient_mock,
        engines=[SUPERTONIC_ENGINE, OMNIVOICE_ENGINE],
        voices={"M3": "supertonic", "anna": "omnivoice"},
    )
    await setup_entry(hass, config_entry)
    mock_server(aioclient_mock, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    new = "http://new.example:7788"
    mock_server(
        aioclient_mock
    )  # a plain old server (404 on /api/engines) at the new URL
    for method, path, kwargs in (
        ("get", "/v1/health", {"json": {"status": "ok"}}),
        ("get", "/v1/styles", {"json": {"styles": [{"name": "M3"}]}}),
        ("get", "/api/engines", {"status": 404, "json": {"detail": "Not Found"}}),
        ("post", "/v1/tts", {"content": WAV}),
    ):
        aioclient_mock.request(method, f"{new}{path}", **kwargs)

    async def move_then_fail(*_a: object, **_k: object) -> dict[str, None]:
        hass.config_entries.async_update_entry(config_entry, data={CONF_URL: new})
        await hass.async_block_till_done()
        raise TonicError("down")

    with patch(f"{TTS}.async_get_voices", move_then_fail):
        async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.runtime_data.catalog.voices == {
        "M3": None
    }  # not the old server's


async def test_later_server_piece_loses_its_id3_tag(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """e3: a later server piece with an ID3 tag (ffmpeg-style) must not land mid-stream."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"content": ID3_TAG + MP3})
    assert await _stream(hass, "Sveiki! ", "Kā iet?") == (
        "mp3",
        ID3_TAG + MP3 + PAUSE + MP3,
    )


def test_format_skips_xing_frame_with_crc() -> None:
    """Info frame after a CRC-protected header sits 2 bytes later."""
    first = bytes((0xFF, 0xFA, 0x92, 0xC4, 0, 0)) + bytes(17) + b"Info"
    first += bytes(418 - len(first))
    fmt = _mp3_format(first + bytes((0xFF, 0xFB, 0x50, 0xC4)) + bytes(200))
    assert fmt is not None
    assert fmt[1] == 64  # the frame after Info, not Info's own


# Cycle 15: a reload deletes runtime_data until setup sets it again.
async def _reload_until_setup(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    entry: MockConfigEntry,
    gate: asyncio.Event,
) -> None:
    server.clear_requests()

    async def slow(method: str, url: object, data: object) -> None:
        await gate.wait()
        raise TimeoutError

    for path in ("/v1/health", "/v1/styles", "/api/engines"):
        server.get(f"{URL}{path}", side_effect=slow)
    server.post(f"{URL}/v1/tts", exc=TimeoutError())
    hass.config_entries.async_schedule_reload(entry.entry_id)
    for _ in range(200):
        await asyncio.sleep(0)
        if entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
            return
    pytest.fail("reload did not reach setup")


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_fallback_audio_across_reload(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """The fallback's audio is returned while a reload is between unload and setup."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"exc": TimeoutError()})
    gate = asyncio.Event()
    real = backup_tts.async_get_tts_audio

    async def reload_meanwhile(message: str, language: str, options: dict) -> tuple:
        await _reload_until_setup(hass, server, config_entry, gate)
        assert not hasattr(config_entry, "runtime_data")
        return await real(message, language, options)

    backup_tts.async_get_tts_audio = reload_meanwhile  # type: ignore[method-assign]
    try:
        assert (await _speak(hass))[1]
        assert backup_tts.calls
    finally:
        gate.set()
        await hass.async_block_till_done()


async def test_speaker_form_submit_during_reload(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Submitting the speaker form mid-reload aborts, not "Unknown error"."""
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    gate = asyncio.Event()
    await _reload_until_setup(hass, server, config_entry, gate)
    try:
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], SPEAKER_FORM
        )
        assert result["reason"] == "entry_not_loaded"
    finally:
        gate.set()
        await hass.async_block_till_done()


async def test_speaker_flow_probe_across_url_change(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The old server's catalog never reaches the setup of the new URL."""
    new = "http://new.example:7788"
    mock_server(aioclient_mock, voices=["OLD1", "M3"])
    await setup_entry(hass, config_entry)
    old_data = config_entry.runtime_data
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{URL}/api/engines", status=404, json={"detail": "x"})

    async def voices_then_move(method: str, url: object, data: object) -> object:
        hass.config_entries.async_update_entry(config_entry, data={CONF_URL: new})
        for _ in range(500):
            await asyncio.sleep(0)
            if config_entry.state is ConfigEntryState.LOADED and (
                config_entry.runtime_data is not old_data
            ):
                break
        return AiohttpClientMockResponse(
            "GET", YURL(str(url)), json={"styles": [{"name": "OLD1"}, {"name": "M3"}]}
        )

    aioclient_mock.get(f"{URL}/v1/styles", side_effect=voices_then_move)
    aioclient_mock.get(f"{new}/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{new}/v1/styles", json={"styles": [{"name": "NEW1"}]})
    aioclient_mock.get(f"{new}/api/engines", status=404, json={"detail": "x"})
    await _start_speaker_flow(hass, config_entry)
    assert config_entry.runtime_data.catalog.voices == {"NEW1": None}
