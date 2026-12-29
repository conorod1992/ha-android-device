"""Android Device Control integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .card import async_setup_card
from .const import CONF_DASHBOARD_DEVICES
from .notifications import STORE_KEY, STORE_VERSION
from .services import async_register_services, async_unregister_services

_PLATFORMS = (Platform.BUTTON, Platform.SELECT, Platform.NUMBER)


@dataclass(slots=True)
class DashboardRuntime:
    """Serialize option edits and device recovery without unloading alert services."""

    selected: frozenset[str] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closing: bool = False

    async def async_refresh(
        self, hass: HomeAssistant, entry: ConfigEntry, *, reenabled: str | None = None
    ) -> None:
        """Rebuild only entity platforms when the selected device set changes."""
        async with self.lock:
            selected = frozenset(entry.options.get(CONF_DASHBOARD_DEVICES, ()))
            if self.closing or (
                self.selected == selected and reenabled not in selected
            ):
                return
            if self.selected:
                if not await hass.config_entries.async_unload_platforms(
                    entry, _PLATFORMS
                ):
                    return
                self.selected = frozenset()
            registry = er.async_get(hass)
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity.unique_id.partition(":")[0] not in selected:
                    registry.async_remove(entity.entity_id)
            if selected:
                await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
            self.selected = selected

    async def async_unload(self, hass: HomeAssistant, entry: ConfigEntry) -> bool:
        """Drain any in-flight platform refresh before the integration unloads."""
        async with self.lock:
            if self.selected and not await hass.config_entries.async_unload_platforms(
                entry, _PLATFORMS
            ):
                return False
            self.closing = True
            return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Android Device Control from a config entry."""
    if "frontend" in hass.config.components:
        await async_setup_card(hass, entry)
    runtime = entry.runtime_data = DashboardRuntime()

    async def device_updated(event: Event) -> None:
        # HA removes entities when their device is disabled. Observe re-enable
        # at entry level, since an absent entity cannot resubscribe itself.
        device_id = event.data["device_id"]
        if (
            entry.state is ConfigEntryState.LOADED
            and runtime.selected
            and device_id in runtime.selected
            and event.data["action"] == "update"
            and "disabled_by" in event.data.get("changes", {})
            and (device := dr.async_get(hass).async_get(device_id))
            and not device.disabled
        ):
            await runtime.async_refresh(hass, entry, reenabled=device_id)

    if CONF_DASHBOARD_DEVICES in entry.options:
        await runtime.async_refresh(hass, entry)
    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, device_updated)
    )
    entry.async_on_unload(entry.add_update_listener(runtime.async_refresh))
    async_register_services(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Android Device Control."""
    if not await entry.runtime_data.async_unload(hass, entry):
        return False
    await async_unregister_services(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, _entry: ConfigEntry) -> None:
    """Forget private session metadata only on permanent entry deletion."""
    await Store(hass, STORE_VERSION, STORE_KEY).async_remove()
