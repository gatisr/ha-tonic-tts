"""Tests for a server with several engines, one engine, and none (404)."""

from __future__ import annotations

from typing import Any

from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tonic_tts.const import (
    CONF_SPEED,
    CONF_STEPS,
    CONF_VOICE,
    STEPS_SERVER_DEFAULT,
    SUPPORTED_LANGUAGES,
)
from homeassistant.const import CONF_LANGUAGE
from homeassistant.core import HomeAssistant

from .conftest import (
    OMNIVOICE_ENGINE,
    SPEAKER_ID,
    SUPERTONIC_ENGINE,
    TTS_ENTITY,
    mock_server,
    setup_entry,
)
from .test_config_flow import (
    SPEAKER_FORM,
    _start_speaker_flow,
    _suggested,
)

VOICES = {"M1": "supertonic", "Rita": "omnivoice"}
TWO = [SUPERTONIC_ENGINE, OMNIVOICE_ENGINE]


def _steps_options(result: dict[str, Any]) -> list[str]:
    [steps] = [key for key in result["data_schema"].schema if key == CONF_STEPS]
    return result["data_schema"].schema[steps].validators[0].config["options"]


async def test_two_engines_catalog(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Voices map to their engines; languages are the union; the default is first."""
    mock_server(server, engines=TWO, voices=VOICES)
    await setup_entry(hass, config_entry)
    catalog = config_entry.runtime_data.catalog
    assert catalog.engine_of("Rita").name == "omnivoice"
    assert catalog.engine_of("M1").name == "supertonic"
    assert catalog.engine_of("unknown").name == "supertonic"
    assert catalog.languages == ["en", "da", "lv"]
    entity = hass.data["tts"].get_entity(TTS_ENTITY)
    assert entity.supported_languages == ["en", "da", "lv"]


async def test_new_speaker_uses_server_default_steps(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A new speaker sends no steps, and the presets follow its voice's engine."""
    mock_server(server, engines=TWO, voices={**VOICES, "M3": "supertonic"})
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    assert _suggested(result)[CONF_STEPS] == STEPS_SERVER_DEFAULT
    assert _steps_options(result) == ["default", "5", "10", "20"]  # M1: Supertonic

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            **SPEAKER_FORM,
            CONF_VOICE: "Rita",
            CONF_LANGUAGE: "lv",
            CONF_STEPS: STEPS_SERVER_DEFAULT,
        },
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    await hass.async_block_till_done()
    new = [s for s in config_entry.subentries.values() if s.title == "Anna"]
    assert CONF_STEPS not in new[0].data

    mock_server(server, engines=TWO, voices=VOICES)
    entity = hass.data["tts"].get_entity("tts.tonic_anna")
    await entity.async_get_tts_audio("Sveiki", "lv", {})
    assert "steps" not in server.mock_calls[-1][2]


async def test_steps_range_follows_voice_engine(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Steps valid for one engine are refused for a voice of another."""
    mock_server(server, engines=TWO, voices=VOICES)
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    for voice, steps, error in (
        ("Rita", "5", {CONF_STEPS: "steps_out_of_range"}),
        ("M1", "5", None),
    ):
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {**SPEAKER_FORM, CONF_VOICE: voice, CONF_STEPS: steps},
        )
        assert result.get("errors") == error


async def test_existing_speaker_keeps_steps(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Editing a speaker shows its saved steps, not the server default."""
    mock_server(server, engines=TWO, voices={**VOICES, "M3": "supertonic"})
    await setup_entry(hass, config_entry)
    result = await hass.config_entries.subentries.async_init(
        (config_entry.entry_id, "speaker"),
        context={"source": "reconfigure", "subentry_id": SPEAKER_ID},
    )
    assert _suggested(result)[CONF_STEPS] == "10"
    assert config_entry.subentries[SPEAKER_ID].data[CONF_STEPS] == 10


async def test_omnivoice_voice_presets(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A speaker on an OmniVoice voice gets that engine's presets (8-32)."""
    mock_server(server, engines=TWO, voices={"Rita": "omnivoice", "M3": "supertonic"})
    entry = config_entry
    hass.config_entries.async_update_subentry(
        entry,
        entry.subentries[SPEAKER_ID],
        data={CONF_VOICE: "Rita", CONF_LANGUAGE: "lv", CONF_SPEED: 1.0},
    )
    await setup_entry(hass, entry)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "speaker"),
        context={"source": "reconfigure", "subentry_id": SPEAKER_ID},
    )
    assert _suggested(result)[CONF_STEPS] == STEPS_SERVER_DEFAULT
    assert _steps_options(result) == ["default", "10", "20"]


async def test_one_engine(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A server with one engine behaves as that engine."""
    mock_server(server, engines=[OMNIVOICE_ENGINE], voices=["Rita"])
    await setup_entry(hass, config_entry)
    assert config_entry.runtime_data.catalog.languages == ["lv", "en"]
    assert config_entry.runtime_data.catalog.engine_of("Rita").steps_min == 8


async def test_old_server_is_legacy(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A 404 on /api/engines gives the Supertonic constants."""
    await setup_entry(hass, config_entry)
    catalog = config_entry.runtime_data.catalog
    assert catalog.languages == SUPPORTED_LANGUAGES
    assert catalog.engine_of("M3").steps_min == 1
    result = await _start_speaker_flow(hass, config_entry)
    assert "default" not in _steps_options(result)  # old server: explicit steps only


async def test_no_preset_in_range_offers_engine_default(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An engine whose range holds no preset offers its own default step count."""
    engine = {**OMNIVOICE_ENGINE, "steps": {"default": 55, "min": 50, "max": 60}}
    mock_server(server, engines=[engine], voices={"Rita": "omnivoice"})
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    assert _steps_options(result) == ["default", "55"]


async def test_language_must_suit_voice_engine(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An OmniVoice-only language is refused for a Supertonic voice; voices follow language."""
    mock_server(server, engines=TWO, voices=VOICES)
    await setup_entry(hass, config_entry)
    entity = hass.data["tts"].get_entity(TTS_ENTITY)
    assert [v.voice_id for v in entity.async_get_supported_voices("lv")] == ["Rita"]
    assert [v.voice_id for v in entity.async_get_supported_voices("en")] == [
        "M1",
        "Rita",
    ]
    result = await _start_speaker_flow(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**SPEAKER_FORM, CONF_VOICE: "M1", CONF_LANGUAGE: "lv"}
    )
    assert result["errors"] == {CONF_LANGUAGE: "language_not_supported"}
