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
from .const import CONF_ALERT_COUNT, CONF_DASHBOARD_DEVICES, CONF_STOP_ALL
from .notifications import STORE_KEY, STORE_VERSION, reload_cache_key
from .services import async_register_services, async_unregister_services

_PLATFORMS = (Platform.BUTTON, Platform.SELECT, Platform.NUMBER)


@dataclass(slots=True)
class DashboardRuntime:
    """Serialize option edits and device recovery without unloading alert services."""

    selected: frozenset[str] | None = None
    platforms: tuple[Platform, ...] = ()
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closing: bool = False
    stop_all: bool = False

    async def async_refresh(
        self, hass: HomeAssistant, entry: ConfigEntry, *, reenabled: str | None = None
    ) -> None:
        """Rebuild only entity platforms when the selected device set changes."""
        async with self.lock:
            selected = frozenset(entry.options.get(CONF_DASHBOARD_DEVICES, ()))
            count = entry.options.get(CONF_ALERT_COUNT, False)
            stop_all = entry.options.get(CONF_STOP_ALL, False)
            buttons = (Platform.BUTTON,) if stop_all else ()
            platforms = (_PLATFORMS if selected else buttons) + (
                (Platform.SENSOR,) if count else ()
            )
            if self.closing or (
                self.selected == selected
                and self.stop_all == stop_all
                and self.platforms == platforms
                and reenabled not in selected
            ):
                return
            if self.platforms:
                if not await hass.config_entries.async_unload_platforms(
                    entry, self.platforms
                ):
                    return
                self.platforms = ()
            registry = er.async_get(hass)
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity.domain == Platform.SENSOR:
                    if not count:
                        registry.async_remove(entity.entity_id)
                elif (
                    entity.unique_id == f"{entry.entry_id}:stop_all_alerts" and stop_all
                ):
                    continue
                elif entity.unique_id.partition(":")[0] not in selected:
                    registry.async_remove(entity.entity_id)
            if platforms:
                await hass.config_entries.async_forward_entry_setups(entry, platforms)
            self.platforms = platforms
            self.stop_all = stop_all
            self.selected = selected

    async def async_unload(self, hass: HomeAssistant, entry: ConfigEntry) -> bool:
        """Drain any in-flight platform refresh before the integration unloads."""
        async with self.lock:
            if self.platforms and not await hass.config_entries.async_unload_platforms(
                entry, self.platforms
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

    if entry.options:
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
    hass.data.pop(reload_cache_key(_entry.entry_id), None)
    await Store(hass, STORE_VERSION, STORE_KEY).async_remove()
