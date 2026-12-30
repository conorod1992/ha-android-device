"""Opt-in Find Phone and global alert controls."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_STOP_ALL, DOMAIN, SERVICE_FIND_PHONE, SERVICE_STOP_ALL_ALERTS
from .dashboard import AndroidControl, selected_devices

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add controls only for devices selected in options."""
    controls: list[ButtonEntity] = [
        FindPhoneButton(device) for device in selected_devices(hass, entry)
    ]
    if entry.options.get(CONF_STOP_ALL):
        controls.append(StopAllButton(entry))
    async_add_entities(controls)


class StopAllButton(ButtonEntity):
    """Stop the managed alerts currently known to the integration."""

    _attr_has_entity_name = True
    _attr_translation_key = "stop_all_alerts"

    def __init__(self, entry: ConfigEntry) -> None:
        """Attach one control to this entry, independent of phone selection."""
        self._attr_unique_id = f"{entry.entry_id}:stop_all_alerts"

    async def async_press(self) -> None:
        """Request cancellation and clearing across all phones."""
        await self.hass.services.async_call(
            DOMAIN, SERVICE_STOP_ALL_ALERTS, {}, blocking=True, context=self._context
        )


class FindPhoneButton(AndroidControl, ButtonEntity):
    """Find Phone control for one Android device."""

    _attr_translation_key = "find_phone"

    async def async_press(self) -> None:
        """Start the regular bounded Find Phone session."""
        await self._command(SERVICE_FIND_PHONE)
