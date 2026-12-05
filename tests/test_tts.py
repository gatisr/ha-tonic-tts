"""Tests for the Tonic TTS entity, the fallback and how it is reported."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.tonic_tts.const import (
    CONF_FALLBACK_ENGINE,
    CONF_FALLBACK_LANGUAGE,
    CONF_FALLBACK_VOICE,
    DOMAIN,
    ISSUE_FALLBACK_MISSING,
    RETRY_INTERVAL,
    STEPS_MIN,
    fallback_issue_id,
)
from homeassistant.components.media_source import MediaSourceItem
from homeassistant.components.tts import TextToSpeechEntity
from homeassistant.components.tts.const import DATA_COMPONENT, DATA_TTS_MANAGER
from homeassistant.components.tts.media_source import TTSMediaSource
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util

from .conftest import (
    BACKUP_ENTITY,
    SENSOR_ENTITY,
    SPEAKER_ID,
    TTS_ENTITY,
    WAV,
    BackupTTS,
    mock_server,
    setup_entry,
)

WITH_FALLBACK = {
    CONF_FALLBACK_ENGINE: BACKUP_ENTITY,
    CONF_FALLBACK_LANGUAGE: "lv-LV",
    CONF_FALLBACK_VOICE: "backup-voice",
}


def _entity(hass: HomeAssistant) -> TextToSpeechEntity:
    entity = hass.data[DATA_COMPONENT].get_entity(TTS_ENTITY)
    assert entity is not None
    return entity


async def _speak(
    hass: HomeAssistant, language: str = "lv", options: dict[str, Any] | None = None
) -> tuple[str | None, bytes | None]:
    return await _entity(hass).async_internal_get_tts_audio(
        "Sveiki", language, options or {}
    )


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
    await hass.async_block_till_done()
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
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR_ENTITY).state == STATE_ON

    mock_server(server)
    async_fire_time_changed(hass, dt_util.utcnow() + 2 * RETRY_INTERVAL)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    assert _issue(hass, config_entry) is None
    # The cheapest synthesis, with a voice every server has.
    assert server.mock_calls[-1][2] == {
        "text": "OK",
        "voice": "M1",
        "lang": "en",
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
    await hass.async_block_till_done()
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
    await hass.async_block_till_done()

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
    await hass.async_block_till_done()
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
