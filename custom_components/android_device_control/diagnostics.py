"""Aggregate diagnostic counters for support without copying private payloads."""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration

from .card import REGISTERED
from .const import (
    CONF_ALERT_COUNT,
    CONF_DASHBOARD_DEVICES,
    DATA_FIND_PHONE_MANAGER,
    DATA_NOTIFICATION_MANAGER,
    DOMAIN,
)
from .device import android_registrations, inspect_mobile_app_device


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Report only allow-listed, local facts. Do not send or read session files."""
    integration = await async_get_integration(hass, DOMAIN)
    managers = hass.data.get(DOMAIN, {})
    notifications = managers.get(DATA_NOTIFICATION_MANAGER)
    finder = managers.get(DATA_FIND_PHONE_MANAGER)
    statuses: Counter[str] = Counter()
    devices = dr.async_get(hass)
    wear = disabled = push = fallback = 0
    for device_id, _ in android_registrations(hass):
        info = inspect_mobile_app_device(hass, device_id)
        statuses[info["status"]] += 1
        wear += int(info["metadata"]["wear_os"])
        disabled += int(
            bool((device := devices.async_get(device_id)) and device.disabled)
        )
        push += int(info["verified"]["push_supported"])
        fallback += int(info["ready"] and not info["metadata"]["notify_service"])
    controls = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {
        "version": str(integration.version),
        "mobile_app": {
            "registrations": statuses.total(),
            "status_counts": dict(statuses),
            "push_supported": push,
            "webhook_fallback": fallback,
            "wear_os": wear,
            "disabled": disabled,
        },
        "dashboard": {
            "card_registered": bool(hass.data.get(REGISTERED)),
            "selected_devices": len(entry.options.get(CONF_DASHBOARD_DEVICES, ())),
            "alert_count_enabled": bool(entry.options.get(CONF_ALERT_COUNT)),
            "entities": len(controls),
            "disabled_entities": sum(item.disabled for item in controls),
        },
        "notifications": notifications.diagnostics() if notifications else None,
        "find_phone_sessions": len(finder.sessions) if finder else 0,
    }
