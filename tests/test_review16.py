"""Synthesis timeout per engine, and a fallback check without speakers."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tonic_tts import tts
from custom_components.tonic_tts.api import async_synthesize
from custom_components.tonic_tts.const import (
    MAX_CHARS,
    REQUEST_TIMEOUT,
)
from homeassistant.core import HomeAssistant

from .conftest import (
    OMNIVOICE_ENGINE,
    SUPERTONIC_ENGINE,
    mock_server,
    setup_entry,
)
from .test_engines import VOICES
from .test_tts import _entity

OMNIVOICE_LIMIT_RTF_SECONDS = 150  # 1200 chars at OmniVoice RTF needs well over 45 s


async def _timeout_of(hass: HomeAssistant, voice: str, chars: int) -> float:
    seen: list[float] = []

    async def spy(*args: Any, **kwargs: Any) -> tuple[str, bytes]:
        seen.append(kwargs["total_seconds"])
        return await async_synthesize(*args, **kwargs)

    with patch.object(tts, "async_synthesize", spy):
        await _entity(hass)._async_tonic(  # noqa: SLF001
            "x" * chars, "lv", (voice, None, 1.0), "mp3"
        )
    return seen[0]


async def test_timeout_scales_for_slow_engines_only(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """OmniVoice gets time for a long text; Supertonic, short texts and old servers 45 s."""
    mock_server(
        aioclient_mock, engines=[SUPERTONIC_ENGINE, OMNIVOICE_ENGINE], voices=VOICES
    )
    await setup_entry(hass, config_entry)
    assert await _timeout_of(hass, "Rita", MAX_CHARS) > OMNIVOICE_LIMIT_RTF_SECONDS
    assert await _timeout_of(hass, "Rita", MAX_CHARS * 10) == await _timeout_of(
        hass, "Rita", MAX_CHARS * 10
    )
    assert await _timeout_of(hass, "Rita", 10) == REQUEST_TIMEOUT
    assert await _timeout_of(hass, "M1", MAX_CHARS) == REQUEST_TIMEOUT
    assert (
        await _timeout_of(hass, "nobody", MAX_CHARS) > OMNIVOICE_LIMIT_RTF_SECONDS
    )  # unlisted: slowest


async def test_legacy_server_keeps_45(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A server without /api/engines keeps the released timeout."""
    mock_server(aioclient_mock)
    await setup_entry(hass, config_entry)
    assert await _timeout_of(hass, "M1", MAX_CHARS) == REQUEST_TIMEOUT


async def test_recovery_without_speakers_does_not_crash(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """The last speaker deleted while the fallback is active: the check just returns."""
    for sid in list(config_entry.subentries):
        hass.config_entries.async_remove_subentry(config_entry, sid)
    await tts._async_check_recovery(hass, config_entry)  # noqa: SLF001
