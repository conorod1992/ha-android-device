"""Config flow for Android Device Control."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import CONF_ALERT_COUNT, CONF_DASHBOARD_DEVICES, CONF_STOP_ALL, DOMAIN
from .device import discover_android_devices

_READINESS_REASONS = {
    "mobile_app_unavailable": "Mobile App setup or reload is incomplete",
    "push_unavailable": "no push channel is registered",
    "notify_target_unavailable": "the Mobile App notify target is unavailable",
}


class AndroidDeviceControlConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create the single integration entry."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        _config_entry: config_entries.ConfigEntry,
    ) -> DashboardOptionsFlow:
        """Offer dashboard controls only for explicitly selected devices."""
        return DashboardOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Discover Android registrations and explain the default setup."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="Android Device Control", data={})
        devices = discover_android_devices(self.hass)
        if not devices:
            return self.async_show_form(step_id="no_devices")
        unready = []
        for device in devices:
            if device["ready"]:
                continue
            reason = _READINESS_REASONS.get(
                device["status"], "Mobile App registration is unavailable"
            )
            unready.append(f"{device['device_name']} ({reason})")
        return self.async_show_form(
            step_id="devices_unready" if unready else "user",
            description_placeholders={
                "device_count": str(len(devices)),
                "device_names": ", ".join(device["device_name"] for device in devices),
                "ready_count": str(sum(device["ready"] for device in devices)),
                **({"unready_devices": "; ".join(unready)} if unready else {}),
            },
        )

    async def async_step_devices_unready(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Allow setup with named devices and an actionable diagnostic next step."""
        return await self.async_step_user(user_input)

    async def async_step_no_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Allow setup while explaining how to add a compatible device later."""
        if user_input is not None:
            return self.async_create_entry(title="Android Device Control", data={})
        return self.async_show_form(step_id="no_devices")


class DashboardOptionsFlow(config_entries.OptionsFlow):
    """Choose devices to expose to dashboards without restarting any alerts."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose Android phones and tablets, allowing an empty selection."""
        errors = {}
        selected = self.config_entry.options.get(CONF_DASHBOARD_DEVICES, [])
        stop = self.config_entry.options.get(CONF_STOP_ALL, False)
        count = self.config_entry.options.get(CONF_ALERT_COUNT, False)
        if user_input is not None:
            stop = user_input.get(CONF_STOP_ALL, False)
            count = user_input.get(CONF_ALERT_COUNT, False)
            selected = list(dict.fromkeys(user_input.get(CONF_DASHBOARD_DEVICES, [])))
            eligible = {
                item["device_id"]
                for item in discover_android_devices(self.hass)
                if not item["metadata"]["wear_os"]
            }
            if all(device in eligible for device in selected):
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_DASHBOARD_DEVICES: selected,
                        CONF_ALERT_COUNT: count,
                        CONF_STOP_ALL: stop,
                    },
                )
            errors[CONF_DASHBOARD_DEVICES] = "unsupported_device"
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_DASHBOARD_DEVICES, default=list(selected)
                    ): selector.DeviceSelector(
                        selector.DeviceSelectorConfig(
                            filter={"integration": "mobile_app"}, multiple=True
                        )
                    ),
                    vol.Optional(
                        CONF_ALERT_COUNT, default=count
                    ): selector.BooleanSelector(),
                    vol.Optional(
                        CONF_STOP_ALL, default=stop
                    ): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )
