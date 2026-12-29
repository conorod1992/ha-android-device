"""Android Device Control integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .notifications import STORE_KEY, STORE_VERSION
from .services import async_register_services, async_unregister_services


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Android Device Control from a config entry."""
    async_register_services(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, _entry: ConfigEntry) -> bool:
    """Unload Android Device Control."""
    await async_unregister_services(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, _entry: ConfigEntry) -> None:
    """Forget private session metadata only on permanent entry deletion."""
    await Store(hass, STORE_VERSION, STORE_KEY).async_remove()
