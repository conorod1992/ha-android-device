"""Make the bundled card available in Home Assistant's dashboard editor."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.loader import async_get_integration

from .const import DATA_FIND_PHONE_MANAGER, DOMAIN
from .find_phone import SIGNAL_FIND_PHONE

CARD_FILE = Path(__file__).with_name("find-phone-card.js")
CARD_PATH = f"/{DOMAIN}/find-phone-card.js"
REGISTERED = f"{DOMAIN}_card_registered"


@websocket_api.websocket_command(
    {"type": f"{DOMAIN}/find_phone_status", "device_id": str}
)
@callback
def subscribe_status(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send only a session flag for this device and keep it current across reloads."""
    device_id = msg["device_id"]
    subscription = msg["id"]

    @callback
    def update(active: bool) -> None:
        connection.send_event(subscription, active)

    connection.subscriptions[subscription] = async_dispatcher_connect(
        hass, SIGNAL_FIND_PHONE + device_id, update
    )
    connection.send_result(subscription)
    manager = hass.data.get(DOMAIN, {}).get(DATA_FIND_PHONE_MANAGER)
    session = manager.sessions.get(device_id) if manager else None
    update(bool(session and session.attempts_sent))


async def async_setup_card(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register process-wide routes once and advertise the module while loaded."""
    if REGISTERED not in hass.data:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_PATH, str(CARD_FILE), cache_headers=False)]
        )
        websocket_api.async_register_command(hass, subscribe_status)
        hass.data[REGISTERED] = True
    integration = await async_get_integration(hass, DOMAIN)
    url = f"{CARD_PATH}?{urlencode({'v': str(integration.version)})}"
    frontend.add_extra_js_url(hass, url)

    @callback
    def remove_url() -> None:
        frontend.remove_extra_js_url(hass, url)

    entry.async_on_unload(remove_url)
