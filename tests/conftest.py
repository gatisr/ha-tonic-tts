"""Fixtures for the Tonic TTS tests."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.tonic_tts.const import (
    CONF_SPEED,
    CONF_STEPS,
    CONF_VOICE,
    DOMAIN,
    SUBENTRY_SPEAKER,
)
from homeassistant.components.tts import TextToSpeechEntity, TtsAudioType, Voice
from homeassistant.components.tts.const import DATA_COMPONENT
from homeassistant.config_entries import ConfigSubentryDataWithId
from homeassistant.const import CONF_LANGUAGE, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

URL = "http://tonic.test:7788"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt "
TTS_ENTITY = "tts.tonic_narrator"
SENSOR_ENTITY = "binary_sensor.tonic_fallback_active"
BACKUP_ENTITY = "tts.backup"


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Keep the TTS cache out of the installed test package."""
    return hass_tmp_config_dir


def mock_server(
    aioclient_mock: AiohttpClientMocker,
    *,
    up: bool = True,
    tts: dict[str, Any] | None = None,
) -> None:
    """Register the server's endpoints; ``tts`` overrides the synthesis answer."""
    aioclient_mock.clear_requests()
    if not up:
        for method, path in (
            ("get", "/v1/health"),
            ("get", "/v1/styles"),
            ("post", "/v1/tts"),
        ):
            aioclient_mock.request(method, f"{URL}{path}", exc=TimeoutError())
        return
    aioclient_mock.get(
        f"{URL}/v1/health",
        json={"status": "ok", "model": "supertonic-3", "version": "1.3.1"},
    )
    aioclient_mock.get(
        f"{URL}/v1/styles", json={"styles": [{"name": "F1"}, {"name": "M3"}]}
    )
    aioclient_mock.post(f"{URL}/v1/tts", **(tts or {"content": WAV}))


@pytest.fixture
def server(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """A server that answers."""
    mock_server(aioclient_mock)
    return aioclient_mock


class BackupTTS(TextToSpeechEntity):
    """A stand-in for the engine a speaker falls back to."""

    _attr_name = "Backup"
    _attr_supported_languages = ["en-US", "lv-LV"]
    _attr_default_language = "en-US"
    _attr_supported_options = ["voice"]
    # In the entity registry, like real engines, so it can be renamed.
    _attr_unique_id = "backup"

    def __init__(self) -> None:
        """Record calls; ``fail`` makes the next ones raise."""
        self.entity_id = BACKUP_ENTITY
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail = False
        self.extension, self.audio = "mp3", b"ID3backup"

    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        """Only Latvian has a choice of voices."""
        return [Voice("backup-voice", "Backup voice")] if language == "lv-LV" else None

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> TtsAudioType:
        """Return fixed audio, or fail like an offline cloud engine."""
        self.calls.append((message, language, options))
        if self.fail:
            raise RuntimeError("offline")
        return self.extension, self.audio


@pytest.fixture
async def backup_tts(hass: HomeAssistant) -> BackupTTS:
    """A loaded tts.backup entity."""
    assert await async_setup_component(hass, "tts", {})
    entity = BackupTTS()
    await hass.data[DATA_COMPONENT].async_add_entities([entity])
    return entity


SPEAKER = {CONF_VOICE: "M3", CONF_LANGUAGE: "lv", CONF_STEPS: 10, CONF_SPEED: 1.0}
SPEAKER_ID = "speaker-narrator"


@pytest.fixture
def extra_speaker() -> dict[str, Any]:
    """Settings a test adds to the speaker, e.g. its fallback."""
    return {}


@pytest.fixture
def config_entry(hass: HomeAssistant, extra_speaker: dict[str, Any]) -> MockConfigEntry:
    """A server entry with one speaker, Narrator on M3, added but not set up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Tonic",
        unique_id=URL,
        data={CONF_URL: URL},
        subentries_data=[
            ConfigSubentryDataWithId(
                subentry_id=SPEAKER_ID,
                subentry_type=SUBENTRY_SPEAKER,
                title="Narrator",
                data={**SPEAKER, **extra_speaker},
                unique_id=None,
            )
        ],
    )
    entry.add_to_hass(hass)
    return entry


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up ``entry`` and wait for its platforms."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
