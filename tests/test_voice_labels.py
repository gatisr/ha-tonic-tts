"""Voice labels: the form, Assist, defensive parsing, old servers, engine_disabled."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tonic_tts.api import (
    MAX_LABEL_CHARS,
    MAX_VOICE_CHARS,
    TonicError,
    async_get_engines,
    async_get_voices,
)
from custom_components.tonic_tts.const import CONF_VOICE, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .conftest import (
    OMNIVOICE_ENGINE,
    SUPERTONIC_ENGINE,
    TTS_ENTITY,
    URL,
    mock_server,
    setup_entry,
)
from .test_config_flow import _start_speaker_flow
from .test_tts import WITH_FALLBACK, BackupTTS, _speak, _stream

ENGINES = [
    SUPERTONIC_ENGINE,
    OMNIVOICE_ENGINE,
    {**OMNIVOICE_ENGINE, "name": "voxtream"},
]
STYLES = [
    {"name": "Rita", "engine": "omnivoice", "kind": "builtin", "label": "Rita"},
    {
        "name": "lv-female",
        "engine": "voxtream",
        "kind": "builtin",
        "label": "Latvian · female",
    },
    {"name": "M1", "engine": "supertonic", "kind": "builtin", "label": "M1"},
    {"name": "anna", "engine": "omnivoice", "kind": "cloned", "label": "Anna"},
    {"name": "mix", "engine": "supertonic", "kind": "custom", "label": "Mix"},
]


def _options(result: dict[str, Any]) -> list[dict[str, str]]:
    [voice] = [k for k in result["data_schema"].schema if k == CONF_VOICE]
    return result["data_schema"].schema[voice].config["options"]


async def test_form_groups_and_labels(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Own voices first, then built-ins by engine order; value stays the id."""
    mock_server(server, engines=ENGINES, styles=STYLES)
    await setup_entry(hass, config_entry)
    options = _options(await _start_speaker_flow(hass, config_entry))
    assert [(o["value"], o["label"]) for o in options] == [
        ("anna", "Anna — your voice · OmniVoice"),
        ("mix", "Mix — your voice · Supertonic"),
        ("M1", "M1 — Supertonic"),
        ("Rita", "Rita — OmniVoice"),
        ("lv-female", "Latvian · female — VoXtream"),
    ]


async def test_server_display_name_wins(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A display name from /api/engines is used; Assist gets the same labels."""
    engines = [
        {**e, "display": "Voks"} if e["name"] == "voxtream" else e for e in ENGINES
    ]
    mock_server(server, engines=engines, styles=STYLES)
    await setup_entry(hass, config_entry)
    options = _options(await _start_speaker_flow(hass, config_entry))
    assert options[-1]["label"] == "Latvian · female — Voks"
    entity = hass.data["tts"].get_entity(TTS_ENTITY)
    voices = {v.voice_id: v.name for v in entity.async_get_supported_voices("lv")}
    assert voices["anna"] == "Anna — your voice · OmniVoice"


async def test_old_server_keeps_ids(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """No label or kind: ids and server order, exactly as before."""
    mock_server(server, voices=["Rita", "F1"])
    await setup_entry(hass, config_entry)
    options = _options(await _start_speaker_flow(hass, config_entry))
    assert options == [
        {"value": "Rita", "label": "Rita"},
        {"value": "F1", "label": "F1"},
    ]
    entity = hass.data["tts"].get_entity(TTS_ENTITY)
    assert [(v.voice_id, v.name) for v in entity.async_get_supported_voices("en")] == [
        ("Rita", "Rita"),
        ("F1", "F1"),
    ]


async def test_untrusted_fields_are_bounded(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """Non-strings are dropped, long or control-char labels cut, bad kinds ignored."""
    mock_server(
        server,
        styles=[
            {"name": "a", "label": 5, "kind": "weird"},
            {"name": "b", "label": "x" * 500, "kind": "cloned"},
            {"name": "c", "label": "ok\x00\x1b[31m", "kind": ["cloned"]},
        ],
    )
    voices = await async_get_voices(async_get_clientsession(hass), URL)
    assert voices.labels["b"] == "x" * MAX_LABEL_CHARS
    assert "a" not in voices.labels
    assert voices.labels["c"] == "ok[31m"
    assert voices.kinds == {"b": "cloned"}


DISABLED = {
    "status": 400,
    "json": {"error": {"message": "engine off", "code": "engine_disabled"}},
}


def _no_outage(hass: HomeAssistant, backup_tts: BackupTTS) -> None:
    assert backup_tts.calls == []
    attributes = hass.data["tts"].get_entity(TTS_ENTITY).extra_state_attributes
    assert not attributes["fallback_active"]


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
async def test_engine_disabled_is_clear_and_no_outage(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
) -> None:
    """400 engine_disabled: a clear error, the backup is not called, no repair card."""
    await setup_entry(hass, config_entry)
    mock_server(server, tts=DISABLED)
    with pytest.raises(HomeAssistantError, match="switched off"):
        await _speak(hass)
    _no_outage(hass, backup_tts)


@pytest.mark.parametrize("extra_speaker", [WITH_FALLBACK])
@pytest.mark.parametrize("later", [False, True])
async def test_engine_disabled_while_streaming(
    hass: HomeAssistant,
    server: AiohttpClientMocker,
    backup_tts: BackupTTS,
    config_entry: MockConfigEntry,
    later: bool,
) -> None:
    """The first or a later streamed piece answering engine_disabled: no fallback."""
    await setup_entry(hass, config_entry)
    if later:
        mock_server(server)
        pieces = (
            "Sveiki! ",
            "Kā tev iet šodien? ",
            "Man iet labi. ",
            lambda: mock_server(server, tts=DISABLED),
            "Un tev?",
        )
    else:
        mock_server(server, tts=DISABLED)
        pieces = ("Sveiki! ", "Kā iet?")
    with pytest.raises(HomeAssistantError, match="switched off"):
        await _stream(hass, *pieces)
    _no_outage(hass, backup_tts)


def _engine(**changes: Any) -> dict[str, Any]:
    return {**OMNIVOICE_ENGINE, **changes}


@pytest.mark.parametrize(
    "bad",
    [
        _engine(name="x" * 500, steps={"default": "16", "min": 8, "max": 32}),
        _engine(steps={"default": True, "min": 1, "max": 32}),
        _engine(steps={"default": 16.9, "min": 8, "max": 32}),
        _engine(steps={"default": 500, "min": 200, "max": 1000}),
        _engine(name="\x00\x1b"),
        _engine(languages=[{"code": "l" * 500}]),
        _engine(languages=[{"code": "l\x1bv"}]),
    ],
)
async def test_untrusted_engine_is_refused(
    hass: HomeAssistant, server: AiohttpClientMocker, bad: dict[str, Any]
) -> None:
    """Steps must be real ints inside the form's range, names and codes bounded."""
    mock_server(server, engines=[bad])
    with pytest.raises(TonicError, match="unexpected JSON"):
        await async_get_engines(async_get_clientsession(hass), URL)


async def test_engine_name_is_bounded(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """A long or control-char engine name is cut like the styles' one."""
    mock_server(server, engines=[_engine(name="x" * 500 + "\x1b")])
    [engine] = await async_get_engines(async_get_clientsession(hass), URL) or []
    assert engine.name == "x" * MAX_LABEL_CHARS


async def test_health_model_and_version_are_bounded(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """A non-string or oversized /v1/health model/version never reaches the registry."""
    mock_server(server, health={"model": ["x"], "version": "v" * 500 + "\x00"})
    await setup_entry(hass, config_entry)
    device = next(
        d
        for d in dr.async_entries_for_config_entry(
            dr.async_get(hass), config_entry.entry_id
        )
        if (DOMAIN, config_entry.entry_id) in d.identifiers
    )
    assert device.model is None
    assert device.sw_version == "v" * MAX_LABEL_CHARS


async def test_released_studio_order(
    hass: HomeAssistant, server: AiohttpClientMocker, config_entry: MockConfigEntry
) -> None:
    """Released tonic-studio sends kind but no label: the order stays as it was."""
    kinds = [("F1", "builtin"), ("M1", "builtin"), ("aaa", "custom")]
    mock_server(server, styles=[{"name": n, "kind": k, "path": None} for n, k in kinds])
    await setup_entry(hass, config_entry)
    opts = _options(await _start_speaker_flow(hass, config_entry))
    assert [o["value"] for o in opts] == ["F1", "M1", "aaa"]


async def test_voice_names_dropped_not_cut(
    hass: HomeAssistant, server: AiohttpClientMocker
) -> None:
    """Real ids pass untouched; over-long or control-char ones are dropped."""
    good = ["F1", "lv-female", "a" * 40, "b" * MAX_VOICE_CHARS]
    bad = ["c" * (MAX_VOICE_CHARS + 1), "x\x1by"]
    mock_server(server, styles=[{"name": n} for n in [*bad, *good]])
    voices = await async_get_voices(async_get_clientsession(hass), URL)
    assert list(voices) == good
