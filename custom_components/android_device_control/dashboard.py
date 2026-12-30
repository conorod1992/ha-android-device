"""Opt-in controls backed by existing actions and current Companion sensors."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any, ClassVar

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import (
    async_track_device_registry_updated_event,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started

from .audio import audio_entity_id
from .const import CONF_DASHBOARD_DEVICES, DOMAIN
from .device import MOBILE_APP_DOMAIN, resolve_android_target


def selected_devices(
    hass: HomeAssistant, entry: ConfigEntry
) -> Iterator[dr.DeviceEntry]:
    """Reuse the HA device identity without claiming the Mobile App registry entry."""
    registry = dr.async_get(hass)
    for device_id in entry.options.get(CONF_DASHBOARD_DEVICES, []):
        if (device := registry.async_get(device_id)) and any(
            domain == MOBILE_APP_DOMAIN for domain, _ in device.identifiers
        ):
            yield device


class AndroidControl(Entity):
    """Route commands through the same device validation as automation actions."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_available = False
    sensor: ClassVar[str | None] = None
    _source: str | None = None
    _unsubscribe: CALLBACK_TYPE | None = None

    def __init__(self, device: dr.DeviceEntry) -> None:
        """Attach to the existing device without changing Mobile App ownership."""
        self.device_entry = device
        self._device_id = device.id
        self._attr_unique_id = f"{device.id}:{self._attr_translation_key}"
        self._route_ready = False

    async def async_added_to_hass(self) -> None:
        """Track registration, sensor creation, renames and subsequent readings."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_device_registry_updated_event(
                self.hass, self._device_id, self._refresh
            )
        )
        for event_type in (EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED):
            self.async_on_remove(
                self.hass.bus.async_listen(event_type, self._service_changed)
            )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed
            )
        )
        # Local push can become usable without an entity, service or registry
        # event. Retry only missing routes. This only inspects HA's local state.
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._retry_missing_route, timedelta(minutes=1)
            )
        )
        if self.sensor:
            self.async_on_remove(
                self.hass.bus.async_listen(
                    er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed
                )
            )
            self.async_on_remove(self._detach)
        self._bind()
        if not self.hass.is_running:
            self.async_on_remove(async_at_started(self.hass, self._refresh))

    @callback
    def _retry_missing_route(self, _now: datetime) -> None:
        if not self._route_ready:
            self._bind()
            if self._route_ready:
                self.async_write_ha_state()

    @callback
    def _entry_changed(self, _change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain == MOBILE_APP_DOMAIN:
            self._refresh()

    @callback
    def _service_changed(self, event: Event) -> None:
        if event.data.get("domain") == "notify" and event.data.get(
            "service", ""
        ).startswith("mobile_app"):
            self._refresh()

    @callback
    def _registry_changed(self, event: Event) -> None:
        """Only subscribe to the sensor belonging to this device."""
        entity_id = event.data.get("entity_id", "")
        if not entity_id.startswith("sensor."):
            return
        if self._source is None or self._source not in {
            entity_id,
            event.data.get("old_entity_id"),
        }:
            entry = er.async_get(self.hass).async_get(entity_id)
            if not entry or entry.device_id != self._device_id:
                return
        previous = self._source
        self._bind()
        if previous != self._source:
            self.async_write_ha_state()

    @callback
    def _detach(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None

    @callback
    def _refresh(self, _event: Event | HomeAssistant | None = None) -> None:
        self._bind()
        self.async_write_ha_state()

    @callback
    def _bind(self) -> None:
        target = None
        device = dr.async_get(self.hass).async_get(self._device_id)
        if device and not device.disabled:
            with suppress(ServiceValidationError):
                target = resolve_android_target(self.hass, self._device_id)
        self._route_ready = bool(target and not target.wear_os)
        self._attr_available = self._route_ready
        if not self.sensor:
            return
        entity_id = (
            audio_entity_id(self.hass, target, self.sensor)
            if self._attr_available and target
            else None
        )
        if entity_id != self._source:
            self._detach()
            self._source = entity_id
            if entity_id:
                self._unsubscribe = async_track_state_change_event(
                    self.hass, entity_id, self._read
                )
        self._read()

    @callback
    def _read(self, _event: Event | None = None) -> None:
        state = self.hass.states.get(self._source) if self._source else None
        self._attr_available = self._update_reading(state)
        if _event:
            self.async_write_ha_state()

    def _update_reading(self, _state: State | None) -> bool:
        """Set a valid reported value, or mark the control unavailable."""
        raise NotImplementedError

    async def _command(self, service: str, **fields: Any) -> None:
        await self.hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": self._device_id, **fields},
            blocking=True,
            context=self._context,
        )
