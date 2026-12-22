"""Tests for setup, unload, devices and restoring the fallback state."""

from __future__ import annotations

from dataclasses import asdict

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tonic_tts.api import Engine
from custom_components.tonic_tts.const import (
    CONF_ENGINES,
    CONF_FALLBACK_ENGINE,
    CONF_VOICE,
    DOMAIN,
    ISSUE_FALLBACK_ACTIVE,
    SUBENTRY_SPEAKER,
    fallback_issue_id,
)
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .conftest import (
    BACKUP_ENTITY,
    OMNIVOICE_ENGINE,
    SENSOR_ENTITY,
    SPEAKER,
    SPEAKER_ID,
    TTS_ENTITY,
    mock_server,
    setup_entry,
)

OMNI_STORED = Engine("omnivoice", ["lv"], 8, 4, 32)


async def test_setup_and_unload(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A server device with the sensor, a speaker device under it, and unload."""
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.catalog.voices == {"F1": None, "M3": None}
    devices = {
        d.name: d
        for d in dr.async_entries_for_config_entry(
            dr.async_get(hass), config_entry.entry_id
        )
    }
    server_device = devices["Tonic"]
    assert (server_device.model, server_device.sw_version) == ("supertonic-3", "1.3.1")
    speaker_device = devices["Tonic Narrator"]
    assert speaker_device.via_device_id == server_device.id
    assert speaker_device.config_subentry_id == SPEAKER_ID
    assert hass.states.get(TTS_ENTITY) is not None
    assert hass.states.get(SENSOR_ENTITY) is not None

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.NOT_LOADED


async def test_second_speaker(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Adding a speaker reloads the entry and gives it its own entity."""
    await setup_entry(hass, config_entry)
    hass.config_entries.async_add_subentry(
        config_entry,
        ConfigSubentry(
            data={**SPEAKER, CONF_VOICE: "F1"},
            subentry_type=SUBENTRY_SPEAKER,
            title="Anna",
            unique_id=None,
        ),
    )
    await hass.async_block_till_done()

    assert hass.states.get(TTS_ENTITY) is not None
    assert hass.states.get("tts.tonic_anna") is not None


async def test_setup_with_server_down(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A server that is down must not stop setup: that is what the fallback is for."""
    mock_server(aioclient_mock, up=False)
    await setup_entry(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.catalog.voices == {"M3": None}


async def test_setup_with_server_down_uses_stored_engine(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """An engine fetched once is remembered, so a restart during an outage keeps its languages."""
    mock_server(aioclient_mock, engines=[OMNIVOICE_ENGINE])
    await setup_entry(hass, config_entry)
    assert hass.states.get(TTS_ENTITY) is not None
    assert await hass.config_entries.async_unload(config_entry.entry_id)

    mock_server(aioclient_mock, up=False)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.catalog.languages == ["lv", "en"]


async def test_setup_with_server_down_sorts_voices(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The voice list offered while the server is down is sorted, as released."""
    hass.config_entries.async_add_subentry(
        config_entry,
        ConfigSubentry(
            data={**SPEAKER, CONF_VOICE: "F1"},
            subentry_type=SUBENTRY_SPEAKER,
            title="Anna",
            unique_id=None,
        ),
    )
    mock_server(aioclient_mock, up=False)
    await setup_entry(hass, config_entry)
    assert list(config_entry.runtime_data.catalog.voices) == ["F1", "M3"]


@pytest.mark.parametrize("stored", [[{"name": "omnivoice", "extra": 1}], [{"x": 1}]])
async def test_setup_with_unreadable_stored_engines(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    stored: list[dict[str, object]],
) -> None:
    """Stored engines of another version are ignored, never a failed setup: unknown."""
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, "engines": stored}
    )
    mock_server(aioclient_mock, up=False)
    await setup_entry(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.catalog.unknown


def _create_fallback_issue(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        fallback_issue_id(entry.entry_id),
        is_fixable=False,
        is_persistent=True,
        data={"at": "2026-01-02T12:00:00+00:00"},
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_FALLBACK_ACTIVE,
        translation_placeholders={"reason": "HTTP 500: boom"},
    )


@pytest.mark.parametrize("extra_speaker", [{CONF_FALLBACK_ENGINE: BACKUP_ENTITY}])
async def test_state_restored_from_issue(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """After a restart the sensor agrees with the repair card still shown."""
    _create_fallback_issue(hass, config_entry)
    await setup_entry(hass, config_entry)

    sensor = hass.states.get(SENSOR_ENTITY)
    assert sensor.state == STATE_ON
    assert sensor.attributes["last_fallback_reason"] == "HTTP 500: boom"
    # The latest fallback, not when the card first appeared.
    assert sensor.attributes["last_fallback_at"] == "2026-01-02T12:00:00+00:00"


async def test_issue_dropped_without_fallback(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """With the fallback removed from every speaker, nothing would clear the card."""
    _create_fallback_issue(hass, config_entry)
    await setup_entry(hass, config_entry)

    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    issue_id = fallback_issue_id(config_entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_old_server_clears_stored_engines(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A 404 on /api/engines replaces the stored list with the old-server marker."""
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_ENGINES: [asdict(OMNI_STORED)]}
    )
    mock_server(aioclient_mock)  # no engines: 404
    await setup_entry(hass, config_entry)
    assert config_entry.data[CONF_ENGINES] == []
    assert config_entry.runtime_data.catalog.legacy
