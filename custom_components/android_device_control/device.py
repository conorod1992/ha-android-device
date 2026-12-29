"""Resolve Home Assistant devices to Android Mobile App notify targets."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN

MOBILE_APP_DOMAIN = "mobile_app"
DATA_CONFIG_ENTRIES = "config_entries"
ATTR_OS_NAME = "os_name"
ATTR_OS_VERSION = "os_version"
ATTR_APP_NAME = "app_name"
ATTR_APP_VERSION = "app_version"
DATA_DEVICES = "devices"
ANDROID_BLUETOOTH_TOGGLE_MAX_VERSION = 12
ANDROID_ASSISTANT_STREAM_MIN_VERSION = 17
MOBILE_APP_ERRORS = (AttributeError, ImportError, KeyError, TypeError)


def webhook_id_from_device_id(hass: HomeAssistant, device_id: str) -> str | None:
    """Use Mobile App's current device-to-webhook resolver."""
    from homeassistant.components.mobile_app.util import (  # noqa: PLC0415
        webhook_id_from_device_id,
    )

    return webhook_id_from_device_id(hass, device_id)


def supports_push(hass: HomeAssistant, webhook_id: str) -> bool:
    """Use Mobile App's current push capability check."""
    from homeassistant.components.mobile_app.util import supports_push  # noqa: PLC0415

    return supports_push(hass, webhook_id)


def get_notify_service(hass: HomeAssistant, webhook_id: str) -> str | None:
    """Use Mobile App's exact webhook-to-notify mapping."""
    from homeassistant.components.mobile_app.util import (  # noqa: PLC0415
        get_notify_service,
    )

    return get_notify_service(hass, webhook_id)


@dataclass(frozen=True, slots=True)
class AndroidTarget:
    """A validated Android Mobile App notification target."""

    device_id: str
    device_name: str
    webhook_id: str
    notify_service: str | None
    wear_os: bool = False


def is_wear_os(data: Mapping[str, Any]) -> bool:
    """Identify Wear builds without trusting an editable device name.

    Official phone builds carry -full/-minimal. The Wear release is unflavoured
    and adds one to the base version code (a multiple of six).
    """
    version = str(data.get(ATTR_APP_VERSION, ""))
    model = str(data.get("model", ""))
    if re.search(r"\bwear(?:[ _-]?os)?\b", version, re.IGNORECASE):
        return True
    if re.search(r"\b(?:pixel watch|galaxy watch|wear os)\b", model, re.IGNORECASE):
        return True
    match = re.fullmatch(r"20\d\d\.\d+\.\d+ \((\d{1,10})\)", version)
    return bool(
        match
        and data.get("app_id") == "io.homeassistant.companion.android"
        and int(match[1]) % 6 == 1
    )


def validate_wear_payload(target: AndroidTarget, body: dict[str, Any]) -> None:
    """Only allow functionality handled by Wear's separate messaging client."""
    message = body["message"]
    command = message.startswith("command_") or message in {
        "remove_channel",
        "request_location_update",
    }
    supported = {
        "command_stop_tts",
        "command_beacon_monitor",
        "command_ble_transmitter",
        "command_update_sensors",
    }
    phone_fields = {"actions", "confirmation", "progress", "live_update", "image"}
    if (command and message not in supported) or phone_fields.intersection(
        body.get("data", {})
    ):
        raise _validation_error("unsupported_wear_os", device_name=target.device_name)


def mobile_app_sender(hass: HomeAssistant) -> Any:
    """Return Mobile App's rich payload sender, never a generic notify service."""
    mobile = _mapping(hass.data.get(MOBILE_APP_DOMAIN))
    return getattr(mobile.get("notify"), "async_send_message", None)


def _route_available(hass: HomeAssistant, service: str | None) -> bool:
    if service:
        return hass.services.has_service("notify", service)
    # Duplicate registration names can displace an otherwise healthy webhook.
    return callable(mobile_app_sender(hass))


def validate_delivery_route(hass: HomeAssistant, target: AndroidTarget) -> bool:
    """Recheck a long-lived route and signal when to send by explicit webhook.

    HA named notify services override the target list. A stale service name can
    therefore address a different phone after a rename, reload or collision.
    """
    mobile = _mapping(hass.data.get(MOBILE_APP_DOMAIN))
    notify = mobile.get("notify")
    registered = getattr(notify, "registered_targets", None)
    registered_device = _mapping(mobile.get(DATA_DEVICES)).get(target.webhook_id)
    if getattr(registered_device, "id", None) != target.device_id:
        raise _validation_error("registration_missing", device_name=target.device_name)
    if (
        isinstance(registered, Mapping)
        and target.notify_service
        and registered.get(target.notify_service) == target.webhook_id
    ):
        return False
    if not callable(mobile_app_sender(hass)):
        raise _validation_error("notify_target_missing", device_name=target.device_name)
    return True


def _device_name(device: Any, device_id: str) -> str:
    """Return the best available friendly name for a registry device."""
    if device is None:
        return device_id
    return device.name_by_user or device.name or device_id


def _mapping(value: Any) -> Mapping[str, Any]:
    """Treat incomplete Mobile App runtime containers as unavailable metadata."""
    return value if isinstance(value, Mapping) else {}


def _inspect_registration(
    hass: HomeAssistant, device_id: str, device_exists: bool
) -> dict[str, Any]:
    """Isolate private Mobile App helpers during setup, reload, and API changes."""
    result: dict[str, Any] = {
        "webhook_id": None,
        "entry": None,
        "push_supported": False,
        "notify_service": None,
        "available": True,
    }
    if not device_exists:
        return result
    try:
        mobile_data = hass.data.get(MOBILE_APP_DOMAIN)
        if not isinstance(mobile_data, Mapping):
            result["available"] = False
            return result
        webhook_id = webhook_id_from_device_id(hass, device_id)
        result["webhook_id"] = webhook_id
        entries = mobile_data.get(DATA_CONFIG_ENTRIES)
        if not isinstance(entries, Mapping):
            result["available"] = False
            return result
        entry = entries.get(webhook_id) if webhook_id else None
        result["entry"] = entry
        if webhook_id and entry is not None:
            result["push_supported"] = supports_push(hass, webhook_id)
            result["notify_service"] = get_notify_service(hass, webhook_id)
    except MOBILE_APP_ERRORS:
        result["available"] = False
    return result


def _compatibility_observations(
    *,
    is_android: bool,
    os_version: str | None,
    registration_exists: bool,
    push_supported: bool,
    notify_target_available: bool,
) -> list[str]:
    """Build metadata-based observations without implying runtime verification."""
    observations: list[str] = []
    match = re.match(r"\d+", os_version) if is_android and os_version else None
    android_version = int(match.group()) if match else None
    if (
        android_version is not None
        and android_version > ANDROID_BLUETOOTH_TOGGLE_MAX_VERSION
    ):
        observations.append(
            "Android 13 and newer do not allow direct Bluetooth toggling."
        )
    if (
        android_version is not None
        and android_version < ANDROID_ASSISTANT_STREAM_MIN_VERSION
    ):
        observations.append(
            "The assistant volume stream is only available on Android 17 and newer."
        )
    if registration_exists and not push_supported:
        observations.append(
            "This Mobile App registration does not report an available push channel."
        )
    if push_supported and not notify_target_available:
        observations.append(
            "Push is registered, but its Mobile App notify target is not currently "
            "available."
        )
    return observations


def _compatibility_status(
    *,
    device_exists: bool,
    mobile_app_device: bool,
    registration_exists: bool,
    is_android: bool,
    push_supported: bool,
) -> str:
    """Summarize the first incompatibility Home Assistant can verify."""
    if not device_exists:
        return "device_not_found"
    if not mobile_app_device:
        return "not_mobile_app"
    if not registration_exists:
        return "registration_missing"
    if not is_android:
        return "not_android"
    if not push_supported:
        return "push_unavailable"
    return "notify_target_unavailable"


def inspect_mobile_app_device(hass: HomeAssistant, device_id: str) -> dict[str, Any]:
    """Return facts Home Assistant can verify about a possible Android target."""
    registry_device = dr.async_get(hass).async_get(device_id)
    device_exists = registry_device is not None
    name = _device_name(registry_device, device_id)
    registration = _inspect_registration(hass, device_id, device_exists)
    webhook_id = registration["webhook_id"]
    mobile_app_device = webhook_id is not None
    entry = registration["entry"]
    registration_exists = entry is not None
    entry_data = _mapping(entry.data) if entry else {}
    os_name = str(entry_data.get(ATTR_OS_NAME, "")) or None
    os_version = str(entry_data.get(ATTR_OS_VERSION, "")) or None
    is_android = bool(os_name and os_name.casefold() == "android")
    push_supported = bool(registration["push_supported"])
    notify_service = registration["notify_service"]
    notify_target_available = bool(
        push_supported and _route_available(hass, notify_service)
    )
    ready = bool(
        device_exists
        and mobile_app_device
        and registration_exists
        and is_android
        and push_supported
        and notify_target_available
        and registration["available"]
    )

    observations = _compatibility_observations(
        is_android=is_android,
        os_version=os_version,
        registration_exists=registration_exists,
        push_supported=push_supported,
        notify_target_available=notify_target_available,
    )
    wear_os = is_android and is_wear_os(entry_data)
    if wear_os:
        observations.append(
            "Wear OS supports basic notifications, speech, BLE and sensor updates. "
            "Phone commands, action buttons and delivery receipts are unavailable."
        )
    if ready and not notify_service:
        observations.append(
            "No unique named notify service. Using the device's Mobile App webhook. "
            "Check for duplicate Companion registration names."
        )
    status = (
        "ready"
        if ready
        else _compatibility_status(
            device_exists=device_exists,
            mobile_app_device=mobile_app_device,
            registration_exists=registration_exists,
            is_android=is_android,
            push_supported=push_supported,
        )
    )
    if not registration["available"]:
        status = "mobile_app_unavailable"
        observations.append(
            "Mobile App setup or reload is incomplete. Wait for it to finish, "
            "then run Check device compatibility again."
        )

    return {
        "device_id": device_id,
        "device_name": name,
        "status": status,
        "ready": ready,
        "verified": {
            "device_exists": device_exists,
            "mobile_app_device": mobile_app_device,
            "registration_exists": registration_exists,
            "push_supported": push_supported,
            "notify_target_available": notify_target_available,
        },
        "metadata": {
            "os_name": os_name,
            "os_version": os_version,
            "is_android": is_android,
            "wear_os": wear_os,
            "app_name": entry_data.get(ATTR_APP_NAME),
            "app_version": entry_data.get(ATTR_APP_VERSION),
            "notify_service": (
                f"notify.{notify_service}" if notify_service is not None else None
            ),
        },
        "compatibility_observations": observations,
        "execution": {
            "guaranteed": False,
            "note": (
                "Home Assistant can verify registration and delivery metadata only. "
                "Android permissions, device settings, and command execution are "
                "determined on the device."
            ),
        },
    }


def android_registrations(
    hass: HomeAssistant,
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Iterate current Android registrations, skipping incomplete reload state."""
    mobile_data = _mapping(hass.data.get(MOBILE_APP_DOMAIN))
    registrations = _mapping(mobile_data.get(DATA_CONFIG_ENTRIES))
    devices = _mapping(mobile_data.get(DATA_DEVICES))
    for webhook_id, registry_device in devices.items():
        data = _mapping(getattr(registrations.get(webhook_id), "data", None))
        device_id = getattr(registry_device, "id", None)
        if (
            isinstance(device_id, str)
            and str(data.get(ATTR_OS_NAME, "")).casefold() == "android"
        ):
            yield device_id, data


def discover_android_devices(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Discover current Android Mobile App registrations without contacting them."""
    discovered = [
        inspect_mobile_app_device(hass, device_id)
        for device_id, _ in android_registrations(hass)
    ]
    return sorted(discovered, key=lambda item: item["device_name"].casefold())


def _validation_error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def resolve_android_target(hass: HomeAssistant, device_id: str) -> AndroidTarget:
    """Resolve one device without relying on a generated notify service name."""
    registry = dr.async_get(hass)
    device = registry.async_get(device_id)
    if device is None:
        raise _validation_error("device_not_found", device_id=device_id)

    try:
        webhook_id = webhook_id_from_device_id(hass, device_id)
    except MOBILE_APP_ERRORS as err:
        raise _validation_error(
            "mobile_app_unavailable", device_name=_device_name(device, device_id)
        ) from err
    if webhook_id is None:
        raise _validation_error(
            "not_mobile_app_device", device_name=device.name_by_user or device.name
        )

    mobile_data = hass.data.get(MOBILE_APP_DOMAIN)
    entries = (
        mobile_data.get(DATA_CONFIG_ENTRIES)
        if isinstance(mobile_data, Mapping)
        else None
    )
    if not isinstance(entries, Mapping):
        raise _validation_error(
            "mobile_app_unavailable", device_name=_device_name(device, device_id)
        )

    entry = entries.get(webhook_id)
    if entry is None:
        raise _validation_error(
            "registration_missing", device_name=device.name_by_user or device.name
        )

    os_name = str(_mapping(entry.data).get(ATTR_OS_NAME, ""))
    if os_name.casefold() != "android":
        raise _validation_error(
            "not_android_device", device_name=device.name_by_user or device.name
        )
    try:
        push_supported = supports_push(hass, webhook_id)
        notify_service = get_notify_service(hass, webhook_id)
    except MOBILE_APP_ERRORS as err:
        raise _validation_error(
            "mobile_app_unavailable", device_name=_device_name(device, device_id)
        ) from err

    if not push_supported:
        raise _validation_error(
            "push_not_supported", device_name=device.name_by_user or device.name
        )

    if not _route_available(hass, notify_service):
        raise _validation_error(
            "notify_target_missing", device_name=device.name_by_user or device.name
        )

    return AndroidTarget(
        device_id=device_id,
        device_name=device.name_by_user or device.name,
        webhook_id=webhook_id,
        notify_service=notify_service,
        wear_os=is_wear_os(entry.data),
    )


def resolve_android_targets(
    hass: HomeAssistant, device_ids: list[str]
) -> list[AndroidTarget]:
    """Resolve and validate all targets before any command is dispatched."""
    return [
        resolve_android_target(hass, device_id)
        for device_id in dict.fromkeys(device_ids)
    ]
