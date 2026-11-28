"""The Tonic TTS integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TonicError, async_check_health, async_get_voices
from .const import CONF_FALLBACK_ENGINE, CONF_VOICE, DOMAIN, fallback_issue_id

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.TTS, Platform.BINARY_SENSOR]


@dataclass
class TonicData:
    """What the entities of one server share at runtime."""

    voices: list[str]
    server_device_id: str = ""
    fallback_active: bool = False
    last_fallback_at: str | None = None
    last_fallback_reason: str | None = None


type TonicConfigEntry = ConfigEntry[TonicData]


async def _async_best_effort[T](coro: Awaitable[T], default: T) -> T:
    """Return the result of ``coro``, or ``default`` if the server is down."""
    try:
        return await coro
    except TonicError as err:
        _LOGGER.debug("Server not reachable during setup: %s", err)
        return default


async def async_setup_entry(hass: HomeAssistant, entry: TonicConfigEntry) -> bool:
    """Set up a server and its speakers."""
    session = async_get_clientsession(hass)
    url = entry.data[CONF_URL]

    # A server that is down is exactly the case the fallback exists for, so
    # setup never fails on it: whatever cannot be fetched now is filled in with
    # what the entry already knows.
    configured_voices = sorted({s.data[CONF_VOICE] for s in entry.subentries.values()})
    voices, info = await asyncio.gather(
        _async_best_effort(async_get_voices(session, url), configured_voices),
        _async_best_effort(async_check_health(session, url), {}),
    )
    data = TonicData(voices=voices)

    # The fallback flag lives in memory but the repair issue survives a
    # restart, so pick the degraded state back up from the issue. With no
    # fallback left on any speaker, nothing would ever speak to clear it.
    issue_id = fallback_issue_id(entry.entry_id)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if not any(CONF_FALLBACK_ENGINE in s.data for s in entry.subentries.values()):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    elif issue is not None and issue.active:
        data.fallback_active = True
        data.last_fallback_at = str(issue.data["at"]) if issue.data else None
        data.last_fallback_reason = (issue.translation_placeholders or {}).get("reason")

    # The server device holds the fallback sensor; speaker devices hang off it.
    # Model and version only when the server answered: None would wipe what the
    # registry learnt on an earlier start.
    known: dict[str, Any] = {}
    if model := info.get("model"):
        known["model"] = model
    if version := info.get("version"):
        known["sw_version"] = version
    server = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        entry_type=dr.DeviceEntryType.SERVICE,
        name=entry.title,
        manufacturer="gatisr/ha-tonic-tts",
        configuration_url=f"{url.rstrip('/')}/docs",
        **known,
    )
    data.server_device_id = server.id

    entry.runtime_data = data
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The server URL and speakers (subentries) are read at setup, so any change to
    # them reloads the entry. Entity ids survive: they follow the unique ids.
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: TonicConfigEntry) -> None:
    """Reload after the server URL or speakers changed."""
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: TonicConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
