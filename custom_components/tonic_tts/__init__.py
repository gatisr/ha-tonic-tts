"""The Tonic TTS integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import asdict, dataclass
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_URL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    Catalog,
    TonicError,
    _get,
    _short,
    async_check_health,
    async_get_voices,
    async_resolve_engines,
)
from .const import (
    CONF_ENGINES,
    CONF_FALLBACK_ENGINE,
    CONF_VOICE,
    DOMAIN,
    fallback_issue_id,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.TTS, Platform.BINARY_SENSOR]


@dataclass
class TonicData:
    """What the entities of one server share at runtime."""

    catalog: Catalog
    server_device_id: str = ""
    fallback_active: bool = False
    last_fallback_at: str | None = None
    last_fallback_reason: str | None = None


type TonicConfigEntry = ConfigEntry[TonicData]


def live_data(entry: TonicConfigEntry) -> TonicData | None:
    """Return the runtime data of the entry, None while it has none.

    The one reader of ``runtime_data`` (never raises): a reload deletes it at
    unload and sets a new object only after the setup's awaits. After an await
    compare the result with the one taken before (``is``).
    """
    if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
        return getattr(entry, "runtime_data", None)
    return None


def store_catalog(entry: TonicConfigEntry, data: TonicData, catalog: Catalog) -> bool:
    """Write ``catalog`` into ``data`` only if it is still the entry's runtime data.

    The one writer of a catalog read across an await: a reload or URL change
    makes a new object, and the old server's catalog must not reach it.
    """
    if live_data(entry) is not data:
        return False
    data.catalog = catalog
    return True


async def _async_best_effort[T](coro: Awaitable[T], default: T) -> T:
    """Return the result of ``coro``, or ``default`` if the server is down."""
    try:
        return await coro
    except TonicError as err:
        _LOGGER.debug("Server not reachable during setup: %s", err)
        return default


async def _async_load_catalog(
    hass: HomeAssistant, entry: TonicConfigEntry
) -> tuple[TonicData, dict[str, Any]]:
    """Fetch the catalog and server info; store the engine list found."""
    session = async_get_clientsession(hass)
    url = entry.data[CONF_URL]
    # A server that is down is exactly the case the fallback exists for, so
    # setup never fails on it: whatever cannot be fetched now is filled in with
    # what the entry already knows.
    configured_voices = dict.fromkeys(
        sorted({s.data[CONF_VOICE] for s in entry.subentries.values()})
    )
    voices, info, engines = await asyncio.gather(
        _async_best_effort(async_get_voices(session, url), configured_voices),
        _async_best_effort(async_check_health(session, url), {}),
        _async_best_effort(
            async_resolve_engines(session, url, entry.data.get(CONF_ENGINES)), None
        ),
    )
    # [] (an old server) is stored too, so it is remembered; None (unknown)
    # stores nothing. Before the update listener is added, so this does not reload.
    if engines is not None:
        fresh = [asdict(e) for e in engines]
        if fresh != entry.data.get(CONF_ENGINES):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_ENGINES: fresh}
            )
    return TonicData(catalog=Catalog.from_engines(voices, engines)), info


def _async_restore_fallback(
    hass: HomeAssistant, entry: TonicConfigEntry, data: TonicData
) -> None:
    """Pick the degraded state back up from the repair issue after a restart."""
    # The flag lives in memory but the issue survives. With no fallback left on
    # any speaker, nothing would ever speak to clear it.
    issue_id = fallback_issue_id(entry.entry_id)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if not any(CONF_FALLBACK_ENGINE in s.data for s in entry.subentries.values()):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    elif issue is not None and issue.active:
        data.fallback_active = True
        data.last_fallback_at = str(issue.data["at"]) if issue.data else None
        data.last_fallback_reason = (issue.translation_placeholders or {}).get("reason")


def _async_register_server(
    hass: HomeAssistant, entry: TonicConfigEntry, info: dict[str, Any]
) -> str:
    """Create the server device (it holds the fallback sensor); return its id."""
    # Model and version only when the server answered: None would wipe what the
    # registry learnt on an earlier start.
    known: dict[str, Any] = {}
    if model := _short(_get(info, "model", str)):
        known["model"] = model
    if version := _short(_get(info, "version", str)):
        known["sw_version"] = version
    return (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            name=entry.title,
            manufacturer="gatisr/ha-tonic-tts",
            configuration_url=f"{entry.data[CONF_URL].rstrip('/')}/docs",
            **known,
        )
        .id
    )


async def async_setup_entry(hass: HomeAssistant, entry: TonicConfigEntry) -> bool:
    """Set up a server and its speakers."""
    data, info = await _async_load_catalog(hass, entry)
    _async_restore_fallback(hass, entry, data)
    data.server_device_id = _async_register_server(hass, entry, info)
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
