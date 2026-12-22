"""Base entity shared by the Tonic TTS platforms."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from . import TonicConfigEntry, live_data
from .const import signal_fallback_changed


class TonicEntity(Entity):
    """An entity of one server entry."""

    _attr_has_entity_name = True
    # State is pushed through the dispatcher; Entity would poll every 30 s.
    _attr_should_poll = False

    def __init__(self, entry: TonicConfigEntry) -> None:
        """Remember the entry; its runtime data holds the fallback state."""
        self._entry = entry

    async def async_added_to_hass(self) -> None:
        """Follow fallback state changes, whichever speaker caused them."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_fallback_changed(self._entry.entry_id),
                self.async_write_ha_state,
            )
        )

    @property
    def _fallback_attributes(self) -> dict[str, Any]:
        """Fallback state of the server, for dashboards and automations."""
        data = live_data(self._entry)
        return {
            "fallback_active": bool(data and data.fallback_active),
            "last_fallback_at": data.last_fallback_at if data else None,
            "last_fallback_reason": data.last_fallback_reason if data else None,
        }
