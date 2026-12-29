"""Opt-in Find Phone control for Android phones and tablets."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import SERVICE_FIND_PHONE
from .dashboard import AndroidControl, selected_devices

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add controls only for devices selected in options."""
    async_add_entities(
        FindPhoneButton(device_id, name)
        for device_id, name in selected_devices(hass, entry)
    )


class FindPhoneButton(AndroidControl, ButtonEntity):
    """Find Phone control for one Android device."""

    _attr_translation_key = "find_phone"

    async def async_press(self) -> None:
        """Start the regular bounded Find Phone session."""
        await self._command(SERVICE_FIND_PHONE)
