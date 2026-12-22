"""Tests for the Tonic TTS entity, the fallback and how it is reported."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.tonic_tts.api import LEGACY_ENGINE, Catalog, Engine
from custom_components.tonic_tts.const import (
    CONF_FALLBACK_ENGINE,
    CONF_FALLBACK_LANGUAGE,
    CONF_FALLBACK_VOICE,
    DOMAIN,
    ISSUE_FALLBACK_MISSING,
    RETRY_INTERVAL,
    STEPS_MIN,
    SUPPORTED_LANGUAGES,
    fallback_issue_id,
)
from custom_components.tonic_tts.tts import _cut, _mp3_format, _mp3_silence
from homeassistant.components.media_source import MediaSourceItem
from homeassistant.components.tts import TextToSpeechEntity, TTSAudioRequest
from homeassistant.components.tts.const import DATA_COMPONENT, DATA_TTS_MANAGER
from homeassistant.components.tts.media_source import TTSMediaSource
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util

from .conftest import (
    BACKUP_ENTITY,
    ID3_TAG,
    OMNIVOICE_ENGINE,
    SENSOR_ENTITY,
    SPEAKER_ID,
    SUPERTONIC_ENGINE,
    TTS_ENTITY,
    URL,
    WAV,
    BackupTTS,
    mock_server,
    setup_entry,
)

# One MP3 frame as the server sends it: MPEG-1 Layer III, 128 kbps, 44.1 kHz,
# mono, here with the padding bit set.
MP3 = bytes((0xFF, 0xFB, 0x92, 0xC4)) + bytes(414)
# 0.3 s of silent frames copied from its header, padding bit cleared.
PAUSE = (bytes((0xFF, 0xFB, 0x90, 0xC4)) + bytes(413)) * 11

WITH_FALLBACK = {
    CONF_FALLBACK_ENGINE: BACKUP_ENTITY,
    CONF_FALLBACK_LANGUAGE: "lv-LV",
    CONF_FALLBACK_VOICE: "backup-voice",
}


def _last_synthesis(server: AiohttpClientMocker) -> dict[str, Any]:
    """Return the body of the last synthesis request."""
    return next(c[2] for c in reversed(server.mock_calls) if c[0] == "POST")


def _entity(hass: HomeAssistant) -> TextToSpeechEntity:
    entity = hass.data[DATA_COMPONENT].get_entity(TTS_ENTITY)
    assert entity is not None
    return entity


async def _speak(
    hass: HomeAssistant, language: str = "lv", options: dict[str, Any] | None = None
) -> tuple[str | None, bytes | None]:
    # Through HA's own option and language checks, as tts.speak does.
    entity = _entity(hass)
    language, processed = hass.data[DATA_TTS_MANAGER].process_options(
        entity, language, options or {}
    )
    return await entity.async_internal_get_tts_audio("Sveiki", language, processed)


async def _stream(
    hass: HomeAssistant,
    *chunks: str | Callable[[], None],
    options: dict[str, Any] | None = None,
) -> tuple[str, bytes]:
    """Stream ``chunks`` as Assist does; a callable runs between them."""

    async def message_gen() -> AsyncGenerator[str]:
        for chunk in chunks:
            if callable(chunk):
                chunk()
            else:
                yield chunk

    result = await _entity(hass).internal_async_stream_tts_audio(
        TTSAudioRequest("lv", options or {}, message_gen())
    )
    return result.extension, b"".join([chunk async for chunk in result.data_gen])


def _texts(server: AiohttpClientMocker) -> list[tuple[str, str]]:
    return [
        (call[2]["text"], call[2]["response_format"])
        for call in server.mock_calls
        if call[1].path == "/v1/tts"
    ]


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, fallback_issue_id(entry.entry_id))


def _missing_issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_FALLBACK_MISSING}_{entry.entry_id}"
    )


async def test_speaks_with_tonic(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """The speaker's settings reach the server; a call can override them."""
    await setup_entry(hass, config_entry)

    assert await _speak(hass) == ("wav", WAV)
    assert await _speak(
        hass,
        "en",
        {"voice": "F1", "steps": 20, "speed": 1.5, "preferred_format": "flac"},
    ) == ("wav", WAV)

    payloads = [call[2] for call in server.mock_calls if call[1].path == "/v1/tts"]
    assert payloads == [
        {
            "text": "Sveiki",
            "voice": "M3",
            "lang": "lv",
            "steps": 10,
            "speed": 1.0,
            "response_format": "mp3",
        },
        {
            "text": "Sveiki",
            "voice": "F1",
            "lang": "en",
            "steps": 20,
            "speed": 1.5,
            "response_format": "wav",
        },
    ]
    entity = _entity(hass)
    assert entity.default_language == "lv"
    assert entity.default_options == {"voice": "M3", "steps": 10, "speed": 1.0}
    assert [v.voice_id for v in entity.async_get_supported_voices("lv")] == ["F1", "M3"]
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF


async def test_media_browser_lists_speaker(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    backup_tts: BackupTTS,
) -> None:
    """The media browser can sort the speaker alongside another TTS engine."""
    await setup_entry(hass, config_entry)

    result = await TTSMediaSource(hass).async_browse_media(
        MediaSourceItem(hass, "tts", "", None)
    )

    assert result.children is not None
    assert [(child.identifier, child.title) for child in result.children] == [
        (BACKUP_ENTITY, "Backup"),
        (TTS_ENTITY, "Tonic Narrator"),
    ]
    assert hass.states.get(TTS_ENTITY).attributes["friendly_name"] == "Tonic Narrator"


@pytest.mark.parametrize("options", [{"speed": 5}, {"steps": 0}, {"speed": "fast"}])
async def test_invalid_call_options(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    options: dict[str, Any],
) -> None:
    """An impossible speed or steps is the caller's error, not an outage."""
    await setup_entry(hass, config_entry)
    server.mock_calls.clear()

    with pytest.raises(ServiceValidationError):
        await _speak(hass, options=options)
    assert server.mock_calls == []
    assert _issue(hass, config_entry) is None


async def test_raises_without_fallback(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """With the fallback off, the server's own error reaches the caller."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"status": 500, "json": {"detail": "model crashed"}})

    with pytest.raises(HomeAssistantError, match="HTTP 500: model crashed"):
        await _speak(hass)
    assert _issue(hass, config_entry) is None


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_fallback_is_used_and_reported(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """A failed synthesis speaks with the backup and says so in three places."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"exc": TimeoutError()})

    assert await _speak(hass) == ("mp3", b"ID3backup")
    assert backup_tts.calls == [("Sveiki", "lv-LV", {"voice": "backup-voice"})]

    issue = _issue(hass, config_entry)
    assert issue is not None
    assert issue.is_persistent
    assert issue.translation_placeholders == {
        "name": "Tonic",
        "engine": BACKUP_ENTITY,
        "reason": "server unreachable: TimeoutError",
    }
    sensor = hass.states.get(SENSOR_ENTITY)
    assert sensor.state == STATE_ON
    assert hass.states.get(TTS_ENTITY).attributes["fallback_engine"] == BACKUP_ENTITY
    assert (
        sensor.attributes["last_fallback_reason"] == "server unreachable: TimeoutError"
    )
    assert hass.states.get(TTS_ENTITY).attributes["fallback_active"] is True

    # The next answer from the server clears all of it, and the cached
    # fallback audio with it, but not other engines' cache.
    manager = hass.data[DATA_TTS_MANAGER]
    cache_dir = Path(manager.cache_dir)
    for key in ("a_lv_-_" + TTS_ENTITY, "a_lv_-_" + BACKUP_ENTITY):
        manager.mem_cache[key] = None
        manager.file_cache[key] = f"{key}.mp3"
        await hass.async_add_executor_job(
            (cache_dir / f"{key}.mp3").write_bytes, b"ID3"
        )
    mock_server(server)
    assert await _speak(hass) == ("wav", WAV)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(manager.mem_cache) == set(manager.file_cache) == {"a_lv_-_tts.backup"}
    files = await hass.async_add_executor_job(lambda: list(cache_dir.glob("a_*")))
    assert [f.name for f in files] == ["a_lv_-_tts.backup.mp3"]
    assert _issue(hass, config_entry) is None
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    assert hass.states.get(TTS_ENTITY).attributes["fallback_active"] is False


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_fallback_ends_when_server_is_back(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """Cached messages never reach the engine, so the server is tried again."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")

    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_ON

    mock_server(server)
    async_fire_time_changed(hass, dt_util.utcnow() + 2 * RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    assert _issue(hass, config_entry) is None
    # The cheapest synthesis, with the first speaker's voice.
    assert _last_synthesis(server) == {
        "text": "OK",
        "voice": "M3",
        "lang": "lv",
        "steps": STEPS_MIN,
        "speed": 1.0,
        "response_format": "mp3",
    }


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_refused_call_does_not_fall_back(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """A 422 is the caller's error, a proxy's 401 is an outage."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"status": 422, "json": {"detail": "unknown voice"}})

    with pytest.raises(HomeAssistantError, match="HTTP 422: unknown voice"):
        await _speak(hass)
    assert backup_tts.calls == []
    assert _issue(hass, config_entry) is None

    mock_server(server, tts={"status": 401, "text": "Unauthorized"})
    assert await _speak(hass) == ("mp3", b"ID3backup")
    assert _issue(hass, config_entry) is not None


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize(
    ("fail", "audio", "error"),
    [
        (True, b"ID3backup", r"tts\.backup also failed: offline"),
        (False, b"", r"tts\.backup returned no audio"),
    ],
)
async def test_fallback_failing_too(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    fail: bool,
    audio: bytes,
    error: str,
) -> None:
    """When the backup fails as well, the error names both engines."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    backup_tts.fail = fail
    backup_tts.audio = audio

    with pytest.raises(HomeAssistantError, match=error):
        await _speak(hass)
    # Nothing spoke, so nothing claims the fallback is speaking.
    assert _issue(hass, config_entry) is None
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF


@pytest.mark.parametrize(
    "extra_speaker", [{**WITH_FALLBACK, CONF_FALLBACK_ENGINE: "tts.removed"}]
)
async def test_fallback_engine_missing(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A fallback engine that is gone is an error, not a silent nothing."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)

    with pytest.raises(HomeAssistantError, match=r"tts\.removed is not available"):
        await _speak(hass)


async def _setup_with_registered_backup(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Store the fallback by registry id, as the flow does, then set up."""
    speaker = entry.subentries[SPEAKER_ID]
    registry_id = er.async_get(hass).async_get(BACKUP_ENTITY).id
    hass.config_entries.async_update_subentry(
        entry, speaker, data={**speaker.data, CONF_FALLBACK_ENGINE: registry_id}
    )
    await setup_entry(hass, entry)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_fallback_follows_renamed_engine(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """Renaming the fallback engine's entity id does not break the fallback."""
    await _setup_with_registered_backup(hass, config_entry)
    er.async_get(hass).async_update_entity(
        BACKUP_ENTITY, new_entity_id="tts.backup_renamed"
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    mock_server(server, up=False)

    assert await _speak(hass) == ("mp3", b"ID3backup")
    attributes = hass.states.get(TTS_ENTITY).attributes
    assert attributes["fallback_engine"] == "tts.backup_renamed"
    assert _missing_issue(hass, config_entry) is None


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_removed_engine_raises_repair(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """A deleted fallback engine is reported now, not during the next outage."""
    await _setup_with_registered_backup(hass, config_entry)
    er.async_get(hass).async_remove(BACKUP_ENTITY)
    await hass.async_block_till_done(wait_background_tasks=True)

    issue = _missing_issue(hass, config_entry)
    assert issue is not None
    assert issue.translation_placeholders == {
        "name": "Tonic",
        "speakers": "Narrator",
    }
    mock_server(server, up=False)
    with pytest.raises(HomeAssistantError, match="Tonic TTS failed: server"):
        await _speak(hass)

    # Clearing the fallback in the speaker clears the card.
    speaker = config_entry.subentries[SPEAKER_ID]
    hass.config_entries.async_update_subentry(
        config_entry,
        speaker,
        data={k: v for k, v in speaker.data.items() if k != CONF_FALLBACK_ENGINE},
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _missing_issue(hass, config_entry) is None


async def test_audio_survives_unload_mid_synthesis(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An entry unloaded during synthesis still hands back the audio."""
    await setup_entry(hass, config_entry)
    entity = _entity(hass)
    assert await hass.config_entries.async_unload(config_entry.entry_id)

    assert await entity.async_internal_get_tts_audio("Sveiki", "lv", {}) == (
        "wav",
        WAV,
    )


async def test_streams_answer_in_pieces(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """The first sentence is spoken alone, the rest together, joined by a pause."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"content": MP3})

    # A satellite asking for FLAC still gets pieces: Home Assistant converts.
    assert await _stream(
        hass,
        "Sveiki! Šodien ir 3. decembris, ",
        "un laiks ir labs.",
        " Rīt līs.",
        options={"preferred_format": "flac"},
    ) == ("mp3", MP3 + PAUSE + MP3)
    assert _texts(server) == [
        ("Sveiki!", "mp3"),
        ("Šodien ir 3. decembris, un laiks ir labs. Rīt līs.", "mp3"),
    ]


async def test_whole_message_is_not_split(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A message that comes whole is one synthesis in the format asked for."""
    await setup_entry(hass, config_entry)

    assert await _stream(
        hass, "Sveiki! Kā iet?", options={"preferred_format": "flac"}
    ) == ("wav", WAV)
    assert _texts(server) == [("Sveiki! Kā iet?", "wav")]


async def test_wav_only_server_speaks_whole_answer(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """WAV does not join, so a server ignoring the format gets the answer whole."""
    await setup_entry(hass, config_entry)

    assert await _stream(hass, "Sveiki! ", "Kā iet?") == ("wav", WAV)
    assert _texts(server) == [("Sveiki!", "mp3"), ("Sveiki! Kā iet?", "mp3")]


async def test_streamed_call_options_are_checked(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An impossible speed fails before the server is asked."""
    await setup_entry(hass, config_entry)
    server.mock_calls.clear()

    with pytest.raises(ServiceValidationError):
        await _stream(hass, "Sveiki! ", "Kā iet?", options={"speed": 5})
    assert server.mock_calls == []


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_stream_falls_back_whole(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """When the first piece fails, the fallback speaks the whole answer."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)

    assert await _stream(hass, "Sveiki! ", "Kā iet?") == ("mp3", b"ID3backup")
    assert backup_tts.calls == [("Sveiki! Kā iet?", "lv-LV", {"voice": "backup-voice"})]
    assert _issue(hass, config_entry) is not None


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize("fallback_extension", ["mp3", "wav"])
async def test_stream_falls_back_mid_answer(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    fallback_extension: str,
) -> None:
    """When a later piece fails, the fallback speaks what is left, as MP3."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts={"content": MP3})
    backup_tts.extension = fallback_extension
    conversions = []

    async def convert(
        _hass: HomeAssistant,
        src: str,
        audio: AsyncGenerator[bytes],
        dst: str,
        **kwargs: Any,
    ) -> AsyncGenerator[bytes]:
        conversions.append((src, b"".join([c async for c in audio]), dst, kwargs))
        yield ID3_TAG + b"converted"

    monkeypatch.setattr("custom_components.tonic_tts.tts._async_convert_audio", convert)

    assert await _stream(
        hass,
        "Sveiki! ",
        "Kā ",
        lambda: mock_server(server, up=False),
        "iet? Labi.",
    ) == ("mp3", MP3 + PAUSE + b"converted")
    assert backup_tts.calls == [("Kā iet? Labi.", "lv-LV", {"voice": "backup-voice"})]
    # The header of MP3: 44.1 kHz, mono, 128 kbps.
    assert conversions == [
        (
            fallback_extension,
            b"ID3backup",
            "mp3",
            {"to_sample_rate": 44100, "to_sample_channels": 1, "to_bitrate": 128},
        )
    ]
    assert _issue(hass, config_entry) is not None


@pytest.mark.parametrize(
    ("text", "first", "cut"),
    [
        ("Labi. tad", True, 0),  # a small letter after the full stop
        ("Labi. 5 cilvēki", True, 6),
        ("مرحبا؟ كيف", True, 7),  # no capitals in Arabic
        ("今日は。明日は", True, 4),  # no space after a full-width full stop
        ("本当\uff01\uff1fはい", True, 4),  # no piece of a lone mark
        ("Šodien ir 3. Decembris", True, 0),  # an ordinal, not a sentence end
        ("Labi!» Tad", True, 7),
        ("Pirmkārt:\nOtrkārt", True, 10),
        ("Viens. Divi. Trīs", True, 7),
        ("Viens. Divi. Trīs", False, 0),  # later pieces gather sentences
        ("A" * 200 + ". B. C", False, 205),
        # A long first sentence: the first piece ends at a long enough clause.
        ("Labs, klausies: Divi draugi iet mežā", True, 16),
        ("Labs, gatavs? Ir divi draugi, viens", True, 14),  # the sentence is first
        ("Labi, tad", True, 0),  # too short a clause to go alone
        ("Viens divi trīs \u2013 četri pieci", True, 18),
        ("Viens divi trīs - četri pieci", True, 18),
        ("Rīga-Jūrmala ir tuvu, tikai", True, 22),  # a hyphen in a word
        ("Ceļš ir tieši 3,5 kilometri garš un", True, 0),  # a number, no clause
        ("Labs, klausies: Divi. Trīs", False, 0),  # later pieces keep sentences
    ],
)
def test_sentence_cut(text: str, first: bool, cut: int) -> None:
    """Pieces end at sentence ends, never inside a Latvian ordinal."""
    assert _cut(text, first=first) == cut


def test_silence_needs_layer3() -> None:
    """Other audio joins without a pause rather than with broken frames."""
    assert _mp3_silence(b"ID3backup", 0.3) == b""
    # Past an ID3v2 tag, as ffmpeg writes one, the first frame is found.
    assert _mp3_silence(ID3_TAG + MP3, 0.3) == PAUSE
    assert _mp3_silence(bytes((0xFF, 0xFB, 0xF0, 0xC4)), 0.3) == b""


@pytest.mark.parametrize(
    ("header", "kbps", "rate", "channels", "frame_bytes"),
    [  # headers of files made by ffmpeg/libmp3lame, one second of sine each
        ("fff344c4", 32, 24000, 1, 96),  # MPEG-2 24 kHz mono (OmniVoice, VoXtream)
        ("fff38464", 64, 24000, 2, 192),
        ("fff340c4", 32, 22050, 1, 104),
        ("fff338c4", 24, 16000, 1, 108),
        ("fffb50c4", 64, 44100, 1, 208),
        ("ffe318c4", 8, 8000, 1, 72),  # MPEG-2.5
    ],
)
def test_silence_matches_any_layer3_header(
    header: str, kbps: int, rate: int, channels: int, frame_bytes: int
) -> None:
    """MPEG-1, 2 and 2.5 are parsed, and the pause keeps the stream's own format."""
    head = bytes.fromhex(header)
    assert _mp3_format(head)[1:] == (kbps, rate, channels)
    silence = _mp3_silence(head, 0.3)
    assert silence[:1] == b"\xff"
    assert len(silence) % frame_bytes == 0
    frames = len(silence) // frame_bytes
    samples = 1152 if head[1] >> 3 & 3 == 3 else 576
    assert abs(frames * samples / rate - 0.3) <= samples / rate


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize(
    ("engines", "voices", "language"),
    [
        ([SUPERTONIC_ENGINE], {"F1": "supertonic"}, "en"),
        ([SUPERTONIC_ENGINE], {"F1": None}, "en"),  # an unnamed voice, legacy-like
        ([SUPERTONIC_ENGINE, OMNIVOICE_ENGINE], {"M3": "omnivoice"}, "lv"),  # its own
    ],
    ids=["other_engine_voice", "unnamed_voice", "own_voice"],
)
async def test_retry_language_suits_the_probe_voice(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    engines: list[dict[str, Any]],
    voices: dict[str, str | None],
    language: str,
) -> None:
    """A substituted voice is not asked for the first speaker's language."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    mock_server(server, engines=engines, voices=voices)
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _last_synthesis(server)["lang"] == language


@pytest.mark.parametrize(
    ("voices", "expected"),
    [(["Rita", "M3"], "M3"), (["Rita"], "Rita")],
    ids=["configured_voice_present", "configured_voice_deleted"],
)
@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_with_cloning_server(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    voices: list[str],
    expected: str,
) -> None:
    """No M1 and a minimum of 8 steps: the check uses the configured voice, else the first."""
    mock_server(server, engines=[OMNIVOICE_ENGINE], voices=voices)
    await setup_entry(hass, config_entry)
    assert _entity(hass).supported_languages == ["lv", "en"]
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")

    mock_server(server, engines=[OMNIVOICE_ENGINE], voices=voices)
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    call = _last_synthesis(server)
    assert (call["voice"], call["steps"]) == (expected, 8)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_uses_the_engine_of_the_voice(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """With two engines the minimum steps are the voice's engine's, not the first's."""
    engines = [SUPERTONIC_ENGINE, OMNIVOICE_ENGINE]
    voices = {"M3": "omnivoice", "F1": "supertonic"}
    mock_server(server, engines=engines, voices=voices)
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    mock_server(server, engines=engines, voices=voices)
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    call = _last_synthesis(server)
    assert (call["voice"], call["steps"]) == ("M3", 8)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_does_not_overlap(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """A check still running makes the next tick skip instead of piling up."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    mock_server(server)
    release = asyncio.Event()
    calls = 0

    started = asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> bytes:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return WAV

    with patch("custom_components.tonic_tts.tts.async_synthesize", slow):
        async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
        await started.wait()
        async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL * 2)
        await hass.async_block_till_done()
        assert calls == 1
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_deleted_voice_falls_back_to_m1(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """The first speaker's voice is gone: the check uses M1 when the server has it."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    mock_server(server, voices=["F1", "M1"])
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _last_synthesis(server)["voice"] == "M1"


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_with_old_server_uses_legacy_steps(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """Without /api/engines the check uses the legacy minimum steps."""
    mock_server(server, voices=["F1", "M3"])
    await setup_entry(hass, config_entry)
    assert _entity(hass).supported_languages == SUPPORTED_LANGUAGES
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")

    mock_server(server, voices=["F1", "M3"])
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    call = _last_synthesis(server)
    assert (call["voice"], call["steps"]) == ("M3", STEPS_MIN)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_retry_uses_fresh_voices_after_start_with_server_down(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """A voice deleted while HA started offline is not retried forever."""
    mock_server(server, up=False)
    await setup_entry(hass, config_entry)
    assert await _speak(hass) == ("mp3", b"ID3backup")

    mock_server(server, engines=[OMNIVOICE_ENGINE], voices=["Rita"])
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    call = _last_synthesis(server)
    assert (call["voice"], call["steps"]) == ("Rita", 8)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize("status", [500, 403, 405])
async def test_retry_ignores_unreadable_catalog(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    status: int,
) -> None:
    """An error on /api/engines or /v1/styles never blocks the synthesis check."""
    await setup_entry(hass, config_entry)
    mock_server(server, up=False)
    assert await _speak(hass) == ("mp3", b"ID3backup")
    server.clear_requests()
    server.get(f"{URL}/v1/health", json={"status": "ok"})
    server.get(f"{URL}/v1/styles", status=status)
    server.get(f"{URL}/api/engines", status=status)
    server.post(f"{URL}/v1/tts", content=WAV)
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_upgrade_start_with_server_down_speaks_and_recovers(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """Nothing stored and the server down: the released languages, then the catalog's."""
    assert "engines" not in config_entry.data
    mock_server(aioclient_mock, up=False)
    await setup_entry(hass, config_entry)
    assert _entity(hass).supported_languages == SUPPORTED_LANGUAGES
    assert await _speak(hass) == ("mp3", b"ID3backup")  # falls back, not refused

    mock_server(aioclient_mock, engines=[OMNIVOICE_ENGINE])
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _entity(hass).supported_languages == ["lv", "en"]


async def test_unnamed_voice_is_not_checked_on_a_catalog() -> None:
    """One rule for the form and the entity: an unnamed voice has no known engine."""
    engine = Engine("omnivoice", ["lv"], 16, 8, 32)
    assert Catalog({"x": None}, [engine]).known_engine("x") is None
    assert (
        Catalog({"x": None}, [LEGACY_ENGINE], legacy=True).known_engine("x")
        is LEGACY_ENGINE
    )
    assert Catalog({"x": None}, [LEGACY_ENGINE], unknown=True).known_engine("x") is None
