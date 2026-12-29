"""Optional count of unresolved alerts. No names or messages enter history."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import DATA_NOTIFICATION_MANAGER, DOMAIN, SIGNAL_ALERT_COUNT

PARALLEL_UPDATES = 0


async def async_setup_entry(
    _hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the installation-wide counter only when configured."""
    async_add_entities([AlertCount(entry.entry_id)])


class AlertCount(SensorEntity):
    """Count unacknowledged alerts per device, including retained buttons."""

    _attr_has_entity_name = True
    _attr_translation_key = "alert_count"
    _attr_should_poll = False
    _attr_available = False
    _attr_native_value: int | None = None

    def __init__(self, entry_id: str) -> None:
        """Use a stable identity independent of individual phones."""
        self._attr_unique_id = f"{entry_id}:alert_count"

    async def async_added_to_hass(self) -> None:
        """Follow dispatch and retirements. Recheck late token expiry locally."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_ALERT_COUNT, self._changed)
        )
        self.async_on_remove(
            async_track_time_interval(self.hass, self._refresh, timedelta(minutes=1))
        )
        self._refresh()

    @callback
    def _refresh(self, _now: datetime | None = None) -> None:
        if manager := self.hass.data.get(DOMAIN, {}).get(DATA_NOTIFICATION_MANAGER):
            self._changed(manager.alert_count)

    @callback
    def _changed(self, count: int | None) -> None:
        if count == self._attr_native_value:
            return
        self._attr_available = count is not None
        self._attr_native_value = count
        self.async_write_ha_state()
