"""Tests for the config and speaker flows."""

from __future__ import annotations

import re
from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.tonic_tts.const import (
    CONF_FALLBACK_ENGINE,
    CONF_FALLBACK_LANGUAGE,
    CONF_FALLBACK_VOICE,
    CONF_SPEED,
    CONF_STEPS,
    CONF_VOICE,
    DOMAIN,
    SECTION_FALLBACK,
    SUBENTRY_SPEAKER,
)
from custom_components.tonic_tts.preview import MAX_PREVIEWS, async_create_preview
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_LANGUAGE, CONF_NAME, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData, UnknownFlow
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .conftest import (
    BACKUP_ENTITY,
    SPEAKER,
    SPEAKER_ID,
    TTS_ENTITY,
    URL,
    BackupTTS,
    mock_server,
    setup_entry,
)

OTHER_URL = "http://other.test:7788"
MP3 = b"\xff\xfb\x90\x64"
SPEAKER_FIELDS = {
    CONF_NAME: "Anna",
    CONF_VOICE: "F1",
    CONF_LANGUAGE: "en",
    CONF_STEPS: "12",
    CONF_SPEED: 1.1,
}
SPEAKER_FORM = {**SPEAKER_FIELDS, SECTION_FALLBACK: {}}
# The form's select hands the steps over as a string, like the frontend does.
SPEAKER_INPUT = {**SPEAKER, CONF_STEPS: str(SPEAKER[CONF_STEPS])}


def _with_fallback(form: dict[str, Any], engine: str) -> dict[str, Any]:
    return {**form, SECTION_FALLBACK: {CONF_FALLBACK_ENGINE: engine}}


def _suggested(result: dict[str, Any]) -> dict[str, Any]:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def _start_user_flow(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"
    assert result["description_placeholders"] == {
        "example_url": "http://tonic.local:7788"
    }
    return result


async def _to_speaker_form(hass: HomeAssistant) -> dict[str, Any]:
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL}
    )
    assert result["step_id"] == "speaker"
    return result


async def _start_speaker_flow(
    hass: HomeAssistant, entry: MockConfigEntry
) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_SPEAKER), context={"source": SOURCE_USER}
    )


@pytest.mark.parametrize(("name", "title"), [("Anna", "Anna"), ("", "F1 (en)")])
async def test_user_flow(
    hass: HomeAssistant, server: AiohttpClientMocker, name: str, title: str
) -> None:
    """Server, then the first speaker, then listen and save."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        # Scheme, host case and the trailing slash are normalised.
        result["flow_id"],
        {CONF_URL: f" {URL.removeprefix('http://').upper()}/ "},
    )
    assert result["step_id"] == "speaker"
    assert result["last_step"] is False  # "Next", not "Submit": nothing saved yet

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SPEAKER_FORM, CONF_NAME: name}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "listen"
    assert result["menu_options"] == ["save", "speaker"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert (entry.title, entry.unique_id, entry.data) == (
        "Tonic",
        URL,
        {CONF_URL: URL},
    )
    [speaker] = entry.subentries.values()
    assert (speaker.subentry_type, speaker.title) == (SUBENTRY_SPEAKER, title)
    assert speaker.data == {
        CONF_VOICE: "F1",
        CONF_LANGUAGE: "en",
        CONF_STEPS: 12,
        CONF_SPEED: 1.1,
    }


async def test_second_server_named_by_address(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """Next to another server, the name says which one this is."""
    MockConfigEntry(domain=DOMAIN, unique_id=OTHER_URL, data={}).add_to_hass(hass)
    result = await _to_speaker_form(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SPEAKER_FORM
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    assert result["result"].title == "Tonic (tonic.test:7788)"


async def test_user_flow_suggests_hass_language(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """The speaker form starts with Home Assistant's language; fallback collapsed."""
    hass.config.language = "lv"
    result = await _to_speaker_form(hass)
    assert _suggested(result) == {
        CONF_VOICE: "M1",
        CONF_LANGUAGE: "lv",
        CONF_STEPS: "5",
    }
    schema = result["data_schema"].schema
    [fallback] = [key for key in schema if key == SECTION_FALLBACK]
    assert schema[fallback].options["collapsed"] is True


async def test_user_flow_cannot_connect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An unreachable server keeps the form open with an error, then recovers."""
    mock_server(aioclient_mock, up=False)
    result = await _start_user_flow(hass)
    assert _suggested(result) == {}  # no guess: 127.0.0.1 is often HA itself
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested(result) == {CONF_URL: URL}

    mock_server(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL}
    )
    assert result["step_id"] == "speaker"


async def test_user_flow_already_configured(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """The same server cannot be added twice; it gets more speakers instead."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: URL}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_abandoned_flow_does_not_block(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """A dialog left open by a page reload does not block a new one."""

    async def to_listen_step() -> str:
        result = await _to_speaker_form(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SPEAKER_FORM
        )
        return str(result["flow_id"])

    abandoned = await to_listen_step()
    current = await to_listen_step()

    result = await hass.config_entries.flow.async_configure(
        current, {"next_step_id": "save"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Home Assistant ends the old dialog's flow, so it cannot add a duplicate.
    with pytest.raises(UnknownFlow):
        await hass.config_entries.flow.async_configure(
            abandoned, {"next_step_id": "save"}
        )
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_preview_plays_the_speaker(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """The listen step embeds a player that serves the synthesised sample."""
    result = await _to_speaker_form(hass)
    mock_server(server, tts={"content": MP3})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SPEAKER_FORM, CONF_LANGUAGE: "lv"}
    )

    placeholders = result["description_placeholders"]
    assert placeholders["name"] == "Anna"
    match = re.fullmatch(
        r'<audio controls autoplay src="(.+)"></audio>', placeholders["player"]
    )
    assert match is not None
    assert server.mock_calls[-1][2] == {
        "text": "Sveiki, es esmu Anna.",
        "voice": "F1",
        "lang": "lv",
        "steps": 12,
        "speed": 1.1,
        "response_format": "mp3",
    }

    client = await hass_client_no_auth()
    response = await client.get(match[1])
    assert response.status == 200
    assert response.content_type == "audio/mpeg"
    assert await response.read() == MP3
    assert (await client.get(f"{match[1]}x")).status == 404


async def test_old_previews_are_dropped(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """Only the newest previews stay in memory."""
    assert await async_setup_component(hass, "http", {})
    client = await hass_client_no_auth()
    speaker = {CONF_VOICE: "F1", CONF_STEPS: 10, CONF_SPEED: 1.0}
    urls = [
        await async_create_preview(hass, URL, "Anna", "en", speaker)
        for _ in range(MAX_PREVIEWS + 1)
    ]
    assert (await client.get(urls[0])).status == 404
    assert (await client.get(urls[-1])).status == 200


async def test_change_settings_after_listening(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Back to the form with the choices kept; a failed preview still saves."""
    mock_server(aioclient_mock, tts={"status": 500, "json": {"detail": "boom"}})
    result = await _to_speaker_form(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SPEAKER_FORM
    )
    assert result["step_id"] == "listen_failed"
    assert result["description_placeholders"]["reason"] == "HTTP 500: boom"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "speaker"}
    )
    assert result["step_id"] == "speaker"
    assert _suggested(result) == SPEAKER_FIELDS

    mock_server(aioclient_mock)
    changed = {**SPEAKER_FORM, CONF_VOICE: "M3"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], changed)
    assert result["step_id"] == "listen"
    assert aioclient_mock.mock_calls[-1][2]["voice"] == "M3"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    [speaker] = result["result"].subentries.values()
    assert speaker.data[CONF_VOICE] == "M3"


async def test_add_and_edit_speaker(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Speakers are added and edited as subentries, each its own entity."""
    await setup_entry(hass, config_entry)

    result = await _start_speaker_flow(hass, config_entry)
    assert result["step_id"] == "speaker"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], SPEAKER_FORM
    )
    assert result["step_id"] == "listen"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hass.states.get("tts.tonic_anna") is not None

    result = await config_entry.start_subentry_reconfigure_flow(hass, SPEAKER_ID)
    assert _suggested(result) == {CONF_NAME: "Narrator", **SPEAKER_INPUT}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {**SPEAKER_INPUT, CONF_NAME: "Robot", CONF_SPEED: 0.8, SECTION_FALLBACK: {}},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    speaker = config_entry.subentries[SPEAKER_ID]
    assert (speaker.title, speaker.data[CONF_SPEED]) == ("Robot", 0.8)
    # Same entity id after the rename, so automations keep working.
    assert hass.states.get(TTS_ENTITY).attributes["friendly_name"] == "Tonic Robot"


async def test_edit_unnamed_speaker_follows_voice(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An unnamed speaker is not pinned to its old voice's title when edited."""
    hass.config_entries.async_update_subentry(
        config_entry,
        config_entry.subentries[SPEAKER_ID],
        title=f"{SPEAKER[CONF_VOICE]} ({SPEAKER[CONF_LANGUAGE]})",
    )
    await setup_entry(hass, config_entry)

    result = await config_entry.start_subentry_reconfigure_flow(hass, SPEAKER_ID)
    assert CONF_NAME not in _suggested(result)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**SPEAKER_INPUT, CONF_VOICE: "F2", SECTION_FALLBACK: {}}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    await hass.async_block_till_done()
    assert config_entry.subentries[SPEAKER_ID].title == f"F2 ({SPEAKER[CONF_LANGUAGE]})"


@pytest.mark.parametrize(
    ("language", "suggested", "voice_step", "expected_voice"),
    [("lv", "lv-LV", True, "backup-voice"), ("en", "en-US", False, None)],
)
async def test_speaker_with_fallback(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    language: str,
    suggested: str,
    voice_step: bool,
    expected_voice: str | None,
) -> None:
    """Engine in the speaker form, then its language (matched), then its voice."""
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        _with_fallback({**SPEAKER_FORM, CONF_LANGUAGE: language}, BACKUP_ENTITY),
    )
    assert result["step_id"] == "fallback"
    assert result["description_placeholders"] == {"engine": BACKUP_ENTITY}
    [key] = result["data_schema"].schema
    assert key.default() == suggested

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_FALLBACK_LANGUAGE: suggested}
    )
    if voice_step:
        assert result["step_id"] == "fallback_voice"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {CONF_FALLBACK_VOICE: "backup-voice"}
        )
    assert result["step_id"] == "listen"

    # Back to change only the speed: the fallback is not asked for again.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "speaker"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        _with_fallback(
            {**SPEAKER_FORM, CONF_LANGUAGE: language, CONF_SPEED: 1.2}, BACKUP_ENTITY
        ),
    )
    assert result["step_id"] == "listen"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    [speaker] = [s for s in config_entry.subentries.values() if s.title == "Anna"]
    # By registry id, so renaming the engine does not break the fallback.
    assert (
        speaker.data[CONF_FALLBACK_ENGINE]
        == er.async_get(hass).async_get(BACKUP_ENTITY).id
    )
    assert speaker.data[CONF_FALLBACK_LANGUAGE] == suggested
    assert speaker.data.get(CONF_FALLBACK_VOICE) == expected_voice
    assert speaker.data[CONF_SPEED] == 1.2


@pytest.mark.parametrize(
    "extra_speaker",
    [{CONF_FALLBACK_ENGINE: BACKUP_ENTITY, CONF_FALLBACK_LANGUAGE: "en-US"}],
)
async def test_edit_speaker_fallback(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """The section opens when set; the language is kept; clearing removes it."""
    await setup_entry(hass, config_entry)
    result = await config_entry.start_subentry_reconfigure_flow(hass, SPEAKER_ID)
    schema = result["data_schema"].schema
    [fallback] = [key for key in schema if key == SECTION_FALLBACK]
    assert schema[fallback].options["collapsed"] is False

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _with_fallback(SPEAKER_INPUT, BACKUP_ENTITY)
    )
    [key] = result["data_schema"].schema
    assert key.default() == "en-US"  # kept, though the speaker speaks Latvian

    # Back from the language step: a cleared engine removes the fallback.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_FALLBACK_LANGUAGE: "en-US"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "speaker"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**SPEAKER_INPUT, SECTION_FALLBACK: {}}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    await hass.async_block_till_done()
    assert config_entry.subentries[SPEAKER_ID].data == SPEAKER


@pytest.mark.parametrize(
    "extra_speaker",
    [{CONF_FALLBACK_ENGINE: BACKUP_ENTITY, CONF_FALLBACK_LANGUAGE: "lv-LV"}],
)
async def test_edit_speaker_language_resuggests_fallback(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """A new speaker language suggests a matching fallback language again."""
    await setup_entry(hass, config_entry)
    result = await config_entry.start_subentry_reconfigure_flow(hass, SPEAKER_ID)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        _with_fallback({**SPEAKER_INPUT, CONF_LANGUAGE: "en"}, BACKUP_ENTITY),
    )
    [key] = result["data_schema"].schema
    assert key.default() == "en-US"


async def test_fallback_engine_not_loaded(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An engine that is not loaded keeps the form open with an error."""
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], _with_fallback(SPEAKER_FORM, "tts.missing")
    )
    assert result["step_id"] == "speaker"
    assert result["errors"] == {"base": "fallback_not_found"}


async def test_refuses_own_speaker_as_fallback(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A Tonic speaker as the fallback would loop, so it is refused."""
    await setup_entry(hass, config_entry)
    result = await _start_speaker_flow(hass, config_entry)
    with pytest.raises(InvalidData, match="fallback_engine"):
        await hass.config_entries.subentries.async_configure(
            result["flow_id"], _with_fallback(SPEAKER_FORM, TTS_ENTITY)
        )


async def test_refuses_blank_voice(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """A typed-in voice of only spaces is refused, not saved as a speaker that cannot speak."""
    result = await _to_speaker_form(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SPEAKER_FORM, CONF_VOICE: "  "}
    )
    assert result["step_id"] == "speaker"
    assert result["errors"] == {CONF_VOICE: "voice_required"}


@pytest.mark.parametrize("steps", ["0", "101", "many"])
async def test_refuses_impossible_steps(
    hass: HomeAssistant, server: AiohttpClientMocker, steps: str
) -> None:
    """A typed-in step count outside what the server accepts is refused."""
    result = await _to_speaker_form(hass)
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**SPEAKER_FORM, CONF_STEPS: steps}
        )


async def test_add_speaker_reads_voices_again(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A voice imported on the server after setup shows up without a reload."""
    await setup_entry(hass, config_entry)
    server.clear_requests()
    server.get(f"{URL}/v1/styles", json={"styles": [{"name": "F1"}, {"name": "Rita"}]})

    result = await _start_speaker_flow(hass, config_entry)
    schema = result["data_schema"].schema
    [voice] = [key for key in schema if key == CONF_VOICE]
    assert schema[voice].config["options"] == ["F1", "Rita"]
    assert config_entry.runtime_data.voices == ["F1", "Rita"]


@pytest.mark.parametrize(
    "extra_speaker", [{CONF_FALLBACK_ENGINE: "0123456789abcdef0123456789abcdef"}]
)
async def test_edit_speaker_with_removed_fallback(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """An engine gone from the registry leaves the field empty for a new pick."""
    await setup_entry(hass, config_entry)
    result = await config_entry.start_subentry_reconfigure_flow(hass, SPEAKER_ID)
    schema = result["data_schema"].schema
    [fallback] = [key for key in schema if key == SECTION_FALLBACK]
    # Collapsed exactly when the form has no engine to show.
    assert schema[fallback].options["collapsed"] is True


async def test_add_speaker_needs_loaded_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Without a loaded entry there is no voice list to pick from."""
    result = await _start_speaker_flow(hass, config_entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"


@pytest.mark.parametrize(
    ("title", "new_title"),
    [
        ("Tonic", "Tonic"),
        ("Tonic (tonic.test:7788)", "Tonic (other.test:7788)"),
    ],
)
async def test_reconfigure_server_url(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    title: str,
    new_title: str,
) -> None:
    """The server URL is edited in place; the speakers stay."""
    mock_server(aioclient_mock)
    hass.config_entries.async_update_entry(config_entry, title=title)
    await setup_entry(hass, config_entry)
    aioclient_mock.get(f"{OTHER_URL}/v1/health", json={"status": "ok"})
    aioclient_mock.get(f"{OTHER_URL}/v1/styles", json={"styles": []})

    result = await config_entry.start_reconfigure_flow(hass)
    assert _suggested(result) == {CONF_URL: URL}
    assert result["description_placeholders"] == {
        "example_url": "http://tonic.local:7788"
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: f"{OTHER_URL}/"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data == {CONF_URL: OTHER_URL}
    assert config_entry.unique_id == OTHER_URL
    assert list(config_entry.subentries) == [SPEAKER_ID]
    assert config_entry.title == new_title


@pytest.mark.parametrize(
    ("other_entry", "error"), [(True, "already_configured"), (False, "cannot_connect")]
)
async def test_reconfigure_rejects_server_url(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    other_entry: bool,
    error: str,
) -> None:
    """A URL another entry has, or one that does not answer, is refused."""
    await setup_entry(hass, config_entry)
    if other_entry:
        MockConfigEntry(domain=DOMAIN, unique_id=OTHER_URL, data={}).add_to_hass(hass)
    else:
        server.get(f"{OTHER_URL}/v1/health", exc=TimeoutError())

    result = await config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: OTHER_URL}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_URL: error}
    assert config_entry.data == {CONF_URL: URL}
