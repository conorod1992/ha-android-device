"""Opt-in Media volume control for Android phones and tablets."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .audio import read_volume
from .const import SERVICE_SET_VOLUME
from .dashboard import AndroidControl, selected_devices

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add controls only for devices selected in options."""
    async_add_entities(
        MediaVolumeNumber(device_id, name)
        for device_id, name in selected_devices(hass, entry)
    )


class MediaVolumeNumber(AndroidControl, NumberEntity):
    """Media volume control for one Android device."""

    _attr_translation_key = "media_volume"
    sensor = "volume_music"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def _update_reading(self, state: State | None) -> bool:
        reading = read_volume(state)
        self._attr_native_value = reading.percentage if reading else None
        return reading is not None

    async def async_set_native_value(self, value: float) -> None:
        """Request a percentage on the phone's media stream."""
        await self._command(SERVICE_SET_VOLUME, stream="media", percentage=value)
