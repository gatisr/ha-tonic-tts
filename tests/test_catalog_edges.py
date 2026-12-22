"""Catalog edge states must never make Home Assistant refuse before our code runs."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tonic_tts import api
from custom_components.tonic_tts.const import (
    CONF_ENGINES,
    CONF_STEPS,
    CONF_VOICE,
    RETRY_INTERVAL,
)
from homeassistant.components.tts.const import DATA_TTS_MANAGER
from homeassistant.const import CONF_LANGUAGE, STATE_OFF
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import (
    NOT_FOUND_ENVELOPE,
    SENSOR_ENTITY,
    SPEAKER_ID,
    URL,
    WAV,
    BackupTTS,
    mock_server,
    setup_entry,
)
from .test_config_flow import SPEAKER_FORM, _start_speaker_flow
from .test_tts import WITH_FALLBACK, _entity, _last_synthesis, _speak


def _set_speaker(hass: HomeAssistant, entry: MockConfigEntry, **data: object) -> None:
    speaker = entry.subentries[SPEAKER_ID]
    hass.config_entries.async_update_subentry(
        entry, speaker, data={**speaker.data, **data}
    )


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize("body", ["404 page not found", "<html>Not Found</html>"])
async def test_foreign_404_is_not_legacy(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    body: str,
) -> None:
    """A proxy's 404 during an outage keeps the stored list; the fallback speaks."""
    # The shape setup writes (asdict of Engine), so the list is really usable.
    stored = [
        {
            "name": "omnivoice",
            "languages": ["nb"],
            "steps_default": 16,
            "steps_min": 8,
            "steps_max": 32,
        }
    ]
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_ENGINES: stored}
    )
    _set_speaker(hass, config_entry, **{CONF_VOICE: "nb-female", CONF_LANGUAGE: "nb"})
    mock_server(aioclient_mock, up=False)
    aioclient_mock.get(f"{URL}/api/engines", status=404, text=body)
    await setup_entry(hass, config_entry)
    assert config_entry.data[CONF_ENGINES] == [{**e, "display": ""} for e in stored]
    catalog = config_entry.runtime_data.catalog
    assert not catalog.legacy
    assert not catalog.unknown
    assert catalog.languages == ["nb"]
    assert await _speak(hass, "nb") == ("mp3", b"ID3backup")


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_own_language_never_refused_by_home_assistant(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """Unknown catalog, saved language outside the released ones: ours decides."""
    _set_speaker(hass, config_entry, **{CONF_VOICE: "nb-female", CONF_LANGUAGE: "nb"})
    mock_server(aioclient_mock, up=False)
    await setup_entry(hass, config_entry)
    assert config_entry.runtime_data.catalog.unknown
    assert "nb" in _entity(hass).supported_languages
    hass.data[DATA_TTS_MANAGER].process_options(_entity(hass), None, {})
    assert await _speak(hass, "nb") == ("mp3", b"ID3backup")


@pytest.mark.parametrize("steps", ["0", "-3", "100000"])
async def test_unknown_catalog_still_bounds_steps(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    steps: str,
) -> None:
    """Unknown engine: 1-100, so a saved speaker never fails on every call."""
    mock_server(aioclient_mock, up=False)
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**SPEAKER_FORM, CONF_STEPS: steps}
    )
    assert result["step_id"] == "speaker"
    assert result["errors"]


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_recovery_keeps_unread_voices_and_uses_speaker_language(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """/v1/styles failing in recovery must not shrink the voice list to one."""
    mock_server(aioclient_mock, voices=["F1", "M3", "M5"])
    await setup_entry(hass, config_entry)
    mock_server(aioclient_mock, tts={"exc": TimeoutError()})
    assert await _speak(hass) == ("mp3", b"ID3backup")
    mock_server(aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/v1/styles", status=500)
    aioclient_mock.get(f"{URL}/api/engines", status=404, json=NOT_FOUND_ENVELOPE)
    aioclient_mock.post(f"{URL}/v1/tts", content=WAV)
    async_fire_time_changed(hass, dt_util.utcnow() + RETRY_INTERVAL)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR_ENTITY).state == STATE_OFF
    assert list(config_entry.runtime_data.catalog.voices) == ["F1", "M3", "M5"]
    assert _last_synthesis(aioclient_mock)["lang"] == "lv"


@pytest.mark.parametrize("entry", [1, "x", None, []])
async def test_engines_non_dict_entry_is_unexpected_json(entry: object) -> None:
    """A non-object entry is the same TonicError as other bad JSON, not AttributeError."""
    body = json.dumps([entry]).encode()
    with (
        patch.object(api, "_async_request", AsyncMock(return_value=body)),
        pytest.raises(api.TonicError),
    ):
        await api.async_get_engines(None, URL)  # type: ignore[arg-type]
    with patch.object(api, "_async_request", AsyncMock(return_value=body)):
        assert await api.async_resolve_engines(None, URL, None) is None  # type: ignore[arg-type]


async def test_styles_engine_is_sanitised() -> None:
    """A non-string engine is None; a long/control-char one is bounded and printable."""
    styles = {
        "styles": [
            {"name": "odd", "engine": {"x": 1}, "kind": "builtin", "label": "Odd"},
            {"name": "long", "engine": "e" * 500 + "\u202e\n", "label": "Long"},
        ]
    }
    with patch.object(
        api, "_async_request", AsyncMock(return_value=json.dumps(styles).encode())
    ):
        voices = await api.async_get_voices(None, URL)  # type: ignore[arg-type]
    assert voices["odd"] is None
    assert voices["long"] == "e" * api.MAX_LABEL_CHARS
    catalog = api.Catalog.from_engines(voices, [api.LEGACY_ENGINE])
    catalog.ordered_voices()
    assert len(catalog.voice_label("long")) < 3 * api.MAX_LABEL_CHARS
