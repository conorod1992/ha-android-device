"""Android Device Control integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .card import async_setup_card
from .const import CONF_DASHBOARD_DEVICES
from .notifications import STORE_KEY, STORE_VERSION
from .services import async_register_services, async_unregister_services

_PLATFORMS = (Platform.BUTTON, Platform.SELECT, Platform.NUMBER)


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload only dashboard platforms, keeping active alerts and scripts alive."""
    selected = frozenset(entry.options.get(CONF_DASHBOARD_DEVICES, ()))
    if entry.runtime_data == selected:
        return
    if entry.runtime_data:
        if not await hass.config_entries.async_unload_platforms(entry, _PLATFORMS):
            return
        entry.runtime_data = frozenset()
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id.partition(":")[0] not in selected:
            registry.async_remove(entity.entity_id)
    if selected:
        await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
        entry.runtime_data = selected


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Android Device Control from a config entry."""
    if "frontend" in hass.config.components:
        await async_setup_card(hass, entry)
    entry.runtime_data = None
    if CONF_DASHBOARD_DEVICES in entry.options:
        await _async_options_updated(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    async_register_services(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Android Device Control."""
    if entry.runtime_data and not await hass.config_entries.async_unload_platforms(
        entry, _PLATFORMS
    ):
        return False
    await async_unregister_services(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, _entry: ConfigEntry) -> None:
    """Forget private session metadata only on permanent entry deletion."""
    await Store(hass, STORE_VERSION, STORE_KEY).async_remove()
