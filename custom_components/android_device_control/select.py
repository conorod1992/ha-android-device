"""Opt-in Ringer mode control for Android phones and tablets."""

from __future__ import annotations

from typing import ClassVar

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import SERVICE_SET_RINGER_MODE
from .dashboard import AndroidControl, selected_devices

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add controls only for devices selected in options."""
    async_add_entities(
        RingerModeSelect(device_id, name)
        for device_id, name in selected_devices(hass, entry)
    )


class RingerModeSelect(AndroidControl, SelectEntity):
    """Ringer mode control for one Android device."""

    _attr_translation_key = "ringer_mode"
    sensor = "audio_sensor"
    _attr_options: ClassVar[list[str]] = ["normal", "vibrate", "silent"]

    def _update_reading(self, state: State | None) -> bool:
        self._attr_current_option = (
            state.state if state and state.state in self._attr_options else None
        )
        return self._attr_current_option is not None

    async def async_select_option(self, option: str) -> None:
        """Request the change and wait for actual state from Companion."""
        await self._command(SERVICE_SET_RINGER_MODE, mode=option)
