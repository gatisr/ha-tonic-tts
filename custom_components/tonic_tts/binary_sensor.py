"""Binary sensor that is on while the fallback engine speaks for the server."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TonicConfigEntry, live_data
from .const import DOMAIN
from .entity import TonicEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TonicConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the fallback binary sensor."""
    async_add_entities([TonicFallbackSensor(entry)])


class TonicFallbackSensor(TonicEntity, BinarySensorEntity):
    """On while the last synthesis had to use the fallback engine."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "fallback_active"

    def __init__(self, entry: TonicConfigEntry) -> None:
        """Initialise the sensor from its config entry."""
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}_fallback_active"
        # On the server device: the fallback covers all of its speakers.
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def is_on(self) -> bool:
        """Return whether the fallback engine is in use."""
        data = live_data(self._entry)
        return bool(data and data.fallback_active)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return when and why the fallback was last used."""
        return self._fallback_attributes
