"""Action registration and dispatch for Android Device Control."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from functools import partial
from math import ceil
from typing import Any
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .alert_index import describe_alert, include_dependent_backups, select_alerts
from .apps import packages_for, resolve_app
from .audio import active_media_package, volume_level
from .commands import (
    ALARM_SEARCH_MODES,
    BLE_SETTINGS,
    COMMON_APPS,
    DND_MODES,
    HIGH_ACCURACY_MODES,
    MEDIA_COMMANDS,
    PERSISTENT_MODES,
    RESERVED_NOTIFICATION_MESSAGES,
    RINGER_MODES,
    TTS_PLAYBACK_MODES,
    VOLUME_STREAMS,
    WEEKDAY_NUMBERS,
    ble_configuration_payload,
    delivery_payload,
    dismiss_alarm_payload,
    dismiss_expired_timers_payload,
    intent_payload,
    payload,
    raw_payload,
    resolve_launch_package,
    screen_timeout_payload,
    set_alarm_payload,
    set_timer_payload,
    show_alarms_payload,
    show_timers_payload,
    snooze_alarm_payload,
    toggle_payload,
    tts_payload,
)
from .const import *
from .device import (
    AndroidTarget,
    inspect_mobile_app_device,
    mobile_app_sender,
    resolve_android_targets,
    validate_delivery_route,
    validate_wear_payload,
)
from .find_phone import (
    FindPhoneOptions,
    async_remove_find_phone_manager,
    get_find_phone_manager,
)
from .intents import (
    APP_SETTINGS,
    SETTINGS,
    app_settings_payload,
    calendar_payload,
    camera_payload,
    dial_payload,
    email_payload,
    navigate_payload,
    open_url_payload,
    settings_payload,
    share_text_payload,
    share_url_payload,
    show_map_payload,
    sms_payload,
    web_search_payload,
)
from .notification_payloads import (
    CLEAR_DELIVERY,
    action_id_string,
    image_notification_payload,
    live_update_payload,
    notification_payload,
    presentation_data,
    progress_notification_payload,
    validate_actions,
)
from .notifications import (
    AcknowledgementOptions,
    NotificationManager,
    PrimaryDispatchError,
    async_remove_notification_manager,
    get_notification_manager,
)
from .recipients import notification_recipients, recipient_key
from .runtime import DISPATCH_CONTEXT
from .sessions import AlertOrigin, ResponseGroup

_LOGGER = logging.getLogger(__name__)

PayloadBuilder = Callable[[dict[str, Any]], dict[str, Any]]
PACKAGE_ID_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$"
)
LIVE_UPDATE_TAG_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_ACTION_LABEL_LENGTH = 80
MAX_PERCENTAGE = 100


def _device_ids(value: Any) -> list[str]:
    """Normalize one or more device IDs."""
    values = cv.ensure_list(value)
    if not values:
        raise vol.Invalid("At least one device is required")
    return [cv.string(item) for item in values]


BASE = {vol.Required(ATTR_DEVICE_ID): _device_ids}


def _schema(fields: dict[Any, Any] | None = None) -> vol.Schema:
    return vol.Schema(BASE | (fields or {}), extra=vol.PREVENT_EXTRA)


def _recipient_schema(fields: dict[Any, Any]) -> vol.Schema:
    """Only notifications can expand a selection beyond explicit devices."""
    return vol.Schema(
        {
            vol.Optional(ATTR_DEVICE_ID): _device_ids,
            vol.Optional("person_entity_id"): vol.All(
                cv.entities_domain("person"), vol.Length(min=1)
            ),
            vol.Optional("area_id"): vol.All(
                cv.ensure_list, [_non_empty], vol.Length(min=1)
            ),
            vol.Optional("home_only", default=False): cv.boolean,
            **fields,
        },
        extra=vol.PREVENT_EXTRA,
    )


def _non_empty(value: Any) -> str:
    result = cv.string(value).strip()
    if not result:
        raise vol.Invalid("Value must not be empty")
    return result


def _notification_message(value: Any) -> str:
    """Keep display text separate from Companion's command protocol."""
    message = _non_empty(value)
    if message in RESERVED_NOTIFICATION_MESSAGES:
        raise vol.Invalid(
            "Message is a reserved Companion command. Add descriptive text "
            "or use the dedicated action."
        )
    return message


def _live_update_tag(value: Any) -> str:
    """Validate Companion's strict Live Update replacement identifier."""
    result = cv.string(value)
    if LIVE_UPDATE_TAG_PATTERN.fullmatch(result) is None:
        raise vol.Invalid(
            "Live Update tag must be 1-64 letters, numbers, hyphens, or underscores"
        )
    return result


def _action_label(value: Any) -> str:
    """Validate a Companion notification button label."""
    result = _non_empty(value)
    if len(result) > MAX_ACTION_LABEL_LENGTH:
        raise vol.Invalid("Action labels must be at most 80 characters")
    return result


def _duration(value: Any) -> timedelta:
    """Accept standard HA durations without treating booleans as seconds."""
    if isinstance(value, bool):
        raise vol.Invalid("Use a duration or a number of seconds")
    try:
        duration = cv.positive_time_period(value)
    except OverflowError as err:
        raise vol.Invalid("Duration is out of range") from err
    if duration <= timedelta(0):
        raise vol.Invalid("Duration must be positive")
    return duration


def _expires_after(value: Any) -> timedelta:
    """Bound offline retention to Firebase's supported delivery window."""
    duration = _duration(value)
    if not timedelta(seconds=1) <= duration <= timedelta(days=28):
        raise vol.Invalid("Offline delivery must be between 1 second and 28 days")
    return duration


def _alert_delivery_window(value: Any) -> timedelta:
    """Never queue an alert beyond the lifetime of its button."""
    duration = _duration(value)
    if not 1 <= duration.total_seconds() <= SESSION_TTL:
        raise vol.Invalid("Alert delivery must be between 1 second and 24 hours")
    return duration


def _wait_duration(value: Any) -> timedelta:
    """Bound a blocking response action to one hour."""
    duration = _duration(value)
    if duration > timedelta(hours=1):
        raise vol.Invalid("Waiting for a response is limited to one hour")
    return duration


def _find_phone_repeat_interval(value: Any) -> timedelta:
    """Validate and normalize the delay between Find Phone attempts."""
    duration = _duration(value)
    seconds = duration.total_seconds()
    if not MIN_FIND_PHONE_REPEAT_INTERVAL <= seconds <= MAX_FIND_PHONE_REPEAT_INTERVAL:
        raise vol.Invalid("Repeat interval must be between 3 seconds and 10 minutes")
    return duration


def _ack_repeat_interval(value: Any) -> timedelta:
    """Validate the conservative managed-notification repeat interval."""
    duration = _duration(value)
    seconds = duration.total_seconds()
    if not MIN_ACK_REPEAT_INTERVAL <= seconds <= MAX_ACK_REPEAT_INTERVAL:
        raise vol.Invalid("Repeat interval must be between 1 minute and 1 hour")
    return duration


def _package_id(value: Any) -> str:
    """Validate an Android application package identifier."""
    result = _non_empty(value)
    if PACKAGE_ID_PATTERN.fullmatch(result) is None:
        raise vol.Invalid("Enter a valid Android package ID, such as com.example.app")
    return result


def _clock_fields() -> dict[Any, Any]:
    """Return the shared optional clock-application fields."""
    return {
        vol.Optional("clock_app", default="default"): vol.In(
            {"default", "google_clock", "custom"}
        ),
        vol.Optional("clock_package"): _package_id,
    }


def _app_lock_data(data: dict[str, Any]) -> dict[str, Any]:
    keys = ("app_lock_enabled", "app_lock_timeout", "home_bypass_enabled")
    result = {key: data[key] for key in keys if key in data}
    if not result:
        raise vol.Invalid("Set at least one app lock option")
    return result


def _ble_builder(data: dict[str, Any]) -> dict[str, Any]:
    """Build the backwards-compatible generic BLE configuration command."""
    if data["setting"] == "measured_power":
        try:
            int(data["value"])
        except (TypeError, ValueError, OverflowError) as err:
            raise vol.Invalid("BLE measured power must be a negative number") from err
    return ble_configuration_payload(data["setting"], data["value"])


def _dedicated_ble_builder(setting: str, field: str) -> PayloadBuilder:
    return lambda data: ble_configuration_payload(setting, data[field])


def _friendly_choices(data: dict[str, Any]) -> list[dict[str, str]]:
    """Prefer legacy choices when supplied, otherwise normalize friendly fields."""
    if "choices" in data:
        return data["choices"]
    items = []
    for number in range(1, 4):
        action_id = data.get(f"choice_{number}_id", "").strip()
        label = data.get(f"choice_{number}_label", "").strip()
        if action_id or label:
            if not action_id or not label:
                raise vol.Invalid(f"Choice {number} requires both label and ID")
            items.append({"id": action_id, "title": label})
    return validate_actions(items)


def _high_accuracy_builder(data: dict[str, Any]) -> dict[str, Any]:
    return payload("command_high_accuracy_mode", {"command": data["mode"]})


def _high_accuracy_interval_builder(data: dict[str, Any]) -> dict[str, Any]:
    return payload(
        "command_high_accuracy_mode",
        {
            "command": "high_accuracy_set_update_interval",
            "high_accuracy_update_interval": data["interval"],
        },
    )


def _activity_builder(data: dict[str, Any]) -> dict[str, Any]:
    return intent_payload("command_activity", data)


def _broadcast_builder(data: dict[str, Any]) -> dict[str, Any]:
    return intent_payload("command_broadcast_intent", data)


async def _async_media_control(hass: HomeAssistant, call: ServiceCall) -> None:
    """Keep the required Companion package field even with automatic selection."""
    targets, failures = _resolve_targets_independently(hass, call.data[ATTR_DEVICE_ID])
    data = dict(call.data)
    explicit = (
        resolve_app(data, capability="media")
        if "app" in data or "package_name" in data
        else None
    )

    async def send(target: AndroidTarget) -> None:
        package = explicit or active_media_package(hass, target)
        if not package or PACKAGE_ID_PATTERN.fullmatch(package) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="media_session_unavailable",
                translation_placeholders={"device_name": target.device_name},
            )
        await _async_send(
            hass,
            target,
            payload(
                "command_media",
                {"media_command": data["media_command"], "media_package_name": package},
            ),
        )

    await _async_send_per_target("command_media", targets, send, failures)


def _screen_brightness_builder(data: dict[str, Any]) -> dict[str, Any]:
    """Convert friendly whole percentages, retaining the old raw YAML field."""
    if "brightness" in data:
        percentage = data["brightness"]
        # Integer half-up rounding keeps both endpoints exact and avoids float drift.
        raw_level = (percentage * 255 + 50) // 100
    elif "level" in data:
        raw_level = data["level"]
    else:
        raise vol.Invalid("Brightness is required")
    return payload("command_screen_brightness_level", {"command": raw_level})


async def _async_send(
    hass: HomeAssistant, target: AndroidTarget, notify_payload: dict[str, Any]
) -> None:
    """Dispatch one already validated command."""
    _LOGGER.debug("Dispatching to Android device %s", target.device_id)
    if target.wear_os:
        validate_wear_payload(target, notify_payload)
    service_data = delivery_payload(notify_payload)
    service_data["target"] = [target.webhook_id]
    if validate_delivery_route(hass, target):
        await mobile_app_sender(hass)(**service_data)
        return
    await hass.services.async_call(
        "notify",
        target.notify_service,
        service_data,
        blocking=True,
        context=DISPATCH_CONTEXT.get(),
    )


def _resolve_targets_independently(
    hass: HomeAssistant, device_ids: list[str], *, diagnostic: bool = False
) -> tuple[list[AndroidTarget], list[dict[str, Any]]]:
    """Resolve each selected device without one stale target blocking the rest."""
    targets: list[AndroidTarget] = []
    failures: list[dict[str, Any]] = []
    unique_ids = list(dict.fromkeys(device_ids))
    for device_id in unique_ids:
        try:
            resolved = resolve_android_targets(hass, [device_id])
            target = next(
                (item for item in resolved if item.device_id == device_id), None
            )
            if target is None:
                failures.append(
                    {
                        "device_id": device_id,
                        "device_name": device_id,
                        "dispatched": False,
                        "error": f"Could not resolve {device_id}",
                    }
                )
                continue
            targets.append(target)
        except HomeAssistantError as err:
            if len(unique_ids) == 1 and not diagnostic:
                raise
            failures.append(
                {
                    "device_id": device_id,
                    "device_name": (err.translation_placeholders or {}).get(
                        "device_name", device_id
                    ),
                    "dispatched": False,
                    "error": str(err),
                }
            )
    if unique_ids and not targets and not diagnostic:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="targets_unavailable",
            translation_placeholders={"details": _failure_device_names(failures)},
        )
    return targets, failures


def _result_failures(
    targets: list[AndroidTarget], results: list[Any]
) -> list[dict[str, Any]]:
    """Convert per-target exceptions into the shared dispatch-failure shape."""
    failures: list[dict[str, Any]] = []
    for target, result in zip(targets, results, strict=True):
        if not isinstance(result, BaseException):
            continue
        failures.append(
            {
                "device_id": target.device_id,
                "device_name": target.device_name,
                "dispatched": False,
                "error": str(result) or type(result).__name__,
            }
        )
    return failures


def _failure_device_names(failures: list[dict[str, Any]]) -> str:
    """Retain friendly target names and the cause of each failed dispatch."""
    return "; ".join(
        f"{item['device_name']}: {item['error']}"
        if item.get("error")
        else item["device_name"]
        for item in failures
    )


def _log_partial_failures(operation: str, failures: list[dict[str, Any]]) -> None:
    """Log a concise warning when a best-effort multi-device action partly fails."""
    if not failures:
        return
    detail = "; ".join(
        f"{item['device_name']}: {item.get('error', 'unknown error')}"
        for item in failures
    )
    _LOGGER.warning(
        "%s succeeded for at least one device but failed for %s", operation, detail
    )


async def _async_dispatch_with_response(
    sender: Callable[[AndroidTarget, dict[str, Any]], Awaitable[dict[str, Any] | None]],
    targets: list[AndroidTarget],
    notify_payload: dict[str, Any],
    resolution_failures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Dispatch to every target and describe dispatch, never device execution."""
    results = await asyncio.gather(
        *(sender(target, notify_payload) for target in targets),
        return_exceptions=True,
    )
    response = list(resolution_failures or [])
    for target, result in zip(targets, results, strict=True):
        item: dict[str, Any] = {
            "device_id": target.device_id,
            "device_name": target.device_name,
            "dispatched": not isinstance(result, BaseException),
        }
        if isinstance(result, BaseException):
            item["error"] = str(result)
        elif result:
            item.update(result)
        response.append(item)
    if response and not any(item["dispatched"] for item in response):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dispatch_failed",
            translation_placeholders={"devices": _failure_device_names(response)},
        )
    return _device_response(response)


def _device_response(devices: list[dict[str, Any]]) -> dict[str, Any]:
    if not devices:
        return {"status": "no_recipients", "devices": []}
    return {"devices": devices}


async def _async_notification(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """Send a curated normal or urgent notification."""
    data = dict(call.data)
    targets, resolution_failures = _resolve_targets_independently(
        hass, notification_recipients(hass, data)
    )
    builders = {
        SERVICE_NOTIFY_PROGRESS: progress_notification_payload,
        SERVICE_NOTIFY_IMAGE: image_notification_payload,
        SERVICE_NOTIFY_LIVE_UPDATE: live_update_payload,
    }
    builder = builders.get(call.service)
    notify_payload = (
        builder(data)
        if builder is not None
        else notification_payload(data, urgent=call.service == SERVICE_NOTIFY_URGENT)
    )
    manager = get_notification_manager(hass, partial(_async_send, hass))
    return await _async_dispatch_with_response(
        partial(
            manager.async_deliver_display, urgent=call.service == SERVICE_NOTIFY_URGENT
        ),
        targets,
        notify_payload,
        resolution_failures,
    )


async def _async_test_phone(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """Run receipt diagnostics independently on each device."""
    targets, devices = _resolve_targets_independently(
        hass, notification_recipients(hass, dict(call.data)), diagnostic=True
    )
    manager = get_notification_manager(hass, partial(_async_send, hass))
    results = await asyncio.gather(
        *(
            manager.async_test_phone(t, call.data["timeout"].total_seconds())
            for t in targets
        ),
        return_exceptions=True,
    )
    for target, result in zip(targets, results, strict=True):
        if isinstance(result, BaseException):
            devices.append(
                {
                    "device_id": target.device_id,
                    "device_name": target.device_name,
                    "error": str(result),
                }
            )
        else:
            devices.append(result)
    for item in devices:
        if "error" in item:
            item.update(
                status="error", received=False, latency_ms=None, session_id=None
            )
    return _device_response(devices)


async def _async_ask_and_wait(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """Listen before sending and return the first answer to this script only."""
    selected = notification_recipients(hass, dict(call.data))
    if not selected:
        return {"status": "no_recipients", "devices": []}
    group = ResponseGroup(
        transient=True,
        deadline=asyncio.get_running_loop().time()
        + call.data["timeout"].total_seconds(),
    )
    manager = get_notification_manager(hass, partial(_async_send, hass))
    timeout = call.data["timeout"].total_seconds()
    try:
        result = await manager.async_wait_for_response(
            group.group_id,
            partial(_async_prompt, hass, call, group=group, selected=selected),
            timeout,
        )
        if result["status"] == "timeout":
            # A missing receipt is not evidence that the phone was offline.
            devices = [
                dict(
                    group.deliveries.get(
                        key,
                        {
                            "device_id": key,
                            "session_id": None,
                            "dispatched": None,
                            "received": None,
                            "latency_ms": None,
                        },
                    )
                )
                for key in selected
            ]
            result["devices"] = devices
            result["received"] = (
                any(item["received"] for item in devices)
                if call.data["confirm_delivery"]
                else None
            )
        return {"group_id": group.group_id, **result}
    finally:
        manager.cancel_question(group)


def _prompt_actions(service: str, data: dict[str, Any]) -> list[dict[str, str]]:
    if service == SERVICE_ASK_YES_NO:
        actions = [
            {"id": "yes", "title": data["yes_label"]},
            {"id": "no", "title": data["no_label"]},
        ]
    elif service == SERVICE_PROMPT:
        actions = data["actions"]
    elif service == SERVICE_ASK_TEXT:
        actions = [{"id": "reply", "title": data["reply_label"]}]
    else:
        actions = _friendly_choices(data)
    return actions


async def _async_prompt(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    group: ResponseGroup | None = None,
    selected: list[str] | None = None,
) -> dict[str, Any]:
    """Dispatch independently, optionally sharing a single response group."""
    data = dict(call.data)
    targets, devices = _resolve_targets_independently(
        hass, selected if selected is not None else notification_recipients(hass, data)
    )
    service = call.service
    if service == SERVICE_ASK_AND_WAIT:
        service = {
            "yes_no": SERVICE_ASK_YES_NO,
            "text": SERVICE_ASK_TEXT,
            "choice": SERVICE_ASK_CHOICE,
        }[data["answer_type"]]
        data["timeout"] = max(1, ceil(data["timeout"].total_seconds()))
        if ("choices" in data) != (service == SERVICE_ASK_CHOICE):
            raise vol.Invalid("Provide choices only for a choice question")
    elif data.get("first_response_wins"):
        group = ResponseGroup()
    if data.get("allow_multiple_replies") and group:
        raise vol.Invalid("Use either multiple replies or first response wins")
    actions = _prompt_actions(service, data)
    presentation = presentation_data(data)
    if group:
        group.deliveries.update(
            {
                failure["device_id"]: {
                    **failure,
                    "received": None,
                    "session_id": None,
                    "latency_ms": None,
                }
                for failure in devices
            }
        )
    manager = get_notification_manager(hass, partial(_async_send, hass))
    results = await asyncio.gather(
        *(
            manager.async_prompt(
                target,
                title=data["title"],
                message=data["message"],
                tag=data.get("tag"),
                actions=actions,
                require_unlock=data["require_unlock"],
                show_in_android_auto=data["show_in_android_auto"],
                confirm_delivery=data["confirm_delivery"],
                text_input=service == SERVICE_ASK_TEXT,
                group=group,
                multiple=data.get("allow_multiple_replies", False),
                presentation=presentation,
            )
            for target in targets
        ),
        return_exceptions=True,
    )
    for target, result in zip(targets, results, strict=True):
        item: dict[str, Any] = {
            "device_id": target.device_id,
            "device_name": target.device_name,
            "dispatched": not isinstance(result, BaseException),
        }
        if isinstance(result, BaseException):
            item["error"] = str(result)
        else:
            item["session_id"] = result.session_id
            if group:
                item["group_id"] = group.group_id
        devices.append(item)
    if devices and not any(item["dispatched"] for item in devices):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dispatch_failed",
            translation_placeholders={"devices": _failure_device_names(devices)},
        )
    return _device_response(devices)


def _backup_recipients(
    hass: HomeAssistant, data: dict[str, Any], primary: list[AndroidTarget]
) -> tuple[tuple[AndroidTarget, ...], list[dict[str, Any]]]:
    """Snapshot backup registrations while keeping the primary alert independent."""
    selection = {
        "device_id": data.get("backup_device_id", []),
        "person_entity_id": data.get("backup_person", []),
    }
    if not any(selection.values()):
        return (), []
    try:
        ids = notification_recipients(hass, selection)
    except vol.Invalid as err:
        return (), [{"error": str(err)}]
    selected = {target.device_id for target in primary}
    targets, failures = _resolve_targets_independently(
        hass, [key for key in ids if key not in selected], diagnostic=True
    )
    backups = []
    for target in targets:
        if target.wear_os:
            failures.append(
                {
                    "device_id": target.device_id,
                    "error": "Wear OS cannot acknowledge alerts",
                }
            )
        else:
            backups.append(target)
    if not backups and not failures:
        failures.append(
            {"error": "Choose a backup phone outside the original recipients"}
        )
    return tuple(backups), failures


def _validate_alert_options(data: dict[str, Any]) -> None:
    if "snooze_label" in data and "snooze_duration" not in data:
        raise vol.Invalid("Set a snooze duration to use a snooze label")
    if data.get("snooze_duration") and data["max_attempts"] == MIN_ACK_ATTEMPTS:
        raise vol.Invalid("Snooze requires at least two attempts")
    backup = data.get("backup_person") or data.get("backup_device_id")
    if data["max_attempts"] == MIN_ACK_ATTEMPTS and (
        data.get("escalation_channel") or data["escalation_speech"] or backup
    ):
        raise vol.Invalid("Escalation requires at least two attempts")
    if "backup_after" in data and (
        not backup or data["backup_after"] >= data["max_attempts"]
    ):
        raise vol.Invalid(
            "Choose a backup recipient and a threshold below maximum attempts"
        )


async def _dispatch_alerts(
    manager: NotificationManager,
    targets: list[AndroidTarget] | tuple[AndroidTarget, ...],
    options: AcknowledgementOptions,
    devices: list[dict[str, Any]],
) -> list[tuple[PrimaryDispatchError, dict[str, Any]]]:
    retries = []
    results = await asyncio.gather(
        *(manager.async_start_acknowledgement(target, options) for target in targets),
        return_exceptions=True,
    )
    for target, result in zip(targets, results, strict=True):
        item: dict[str, Any] = {
            "device_id": target.device_id,
            "device_name": target.device_name,
            "dispatched": not isinstance(result, BaseException),
        }
        if isinstance(result, BaseException):
            item["error"] = str(result)
            if isinstance(result, PrimaryDispatchError):
                retries.append((result, item))
        else:
            item.update(
                session_id=result.session_id,
                attempt=1,
                tag=options.tag,
                group_id=options.origin.group_id if options.origin else None,
            )
            if result.initial_error is not None:
                item.update(
                    dispatched=False, retry_scheduled=True, error=result.initial_error
                )
        devices.append(item)
    return retries


async def _start_fallback(
    manager: NotificationManager,
    options: AcknowledgementOptions,
    origin: AlertOrigin,
    devices: list[dict[str, Any]],
) -> None:
    """Start backups immediately when all primary sends failed."""
    fallback_options = replace(
        options,
        origin=replace(origin, backup=True, immediate=True),
        backup_targets=(),
        backup_after=0,
        escalation_speech=False,
    )
    if options.group:
        options.group.backup_started = True
    await _dispatch_alerts(manager, options.backup_targets, fallback_options, devices)


async def _schedule_primary_retries(
    manager: NotificationManager,
    retries: list[tuple[PrimaryDispatchError, dict[str, Any]]],
    origin: AlertOrigin,
) -> None:
    for failure, item in retries:
        if await manager.async_retry_primary(failure):
            session = failure.session
            item.update(
                retry_scheduled=True,
                session_id=session.session_id,
                group_id=origin.group_id,
                tag=session.options.tag,
                attempt=1,
            )


def _primary_targets(
    hass: HomeAssistant, data: dict[str, Any], has_backup: bool
) -> tuple[list[AndroidTarget], list[dict[str, Any]], str | None]:
    try:
        ids = notification_recipients(hass, dict(data))
    except vol.Invalid as err:
        if not has_backup or not any(
            data.get(k)
            for k in ("device_id", "person_entity_id", "area_id", "home_only")
        ):
            raise
        _LOGGER.warning(
            "Primary alert selection failed (%s). Trying configured backups", err
        )
        return (
            [],
            [],
            "unlinked"
            if data.get("person_entity_id") or data.get("home_only")
            else "unavailable",
        )
    targets, failures = _resolve_targets_independently(hass, ids, diagnostic=has_backup)
    if failures and not targets:
        _LOGGER.warning(
            "All selected primary devices are unavailable. Trying configured backups"
        )
        return targets, failures, "unavailable"
    return targets, failures, None if targets else "no_recipients"


async def _async_notify_until_acknowledged(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """Start one bounded managed session per selected Android device."""
    data = dict(call.data)
    _validate_alert_options(data)
    has_backup = bool(data.get("backup_person") or data.get("backup_device_id"))
    targets, devices, reason = _primary_targets(hass, data, has_backup)
    if not targets and not has_backup:
        return _device_response([])
    backups, backup_errors = _backup_recipients(hass, data, targets)
    if backup_errors:
        _LOGGER.warning("Backup selection incomplete. Check the alert response.")
    origin = AlertOrigin(uuid4().hex, recipient_key(dict(call.data)), "tag" not in data)
    options = AcknowledgementOptions(
        title=data["title"],
        message=data["message"],
        tag=data.get("tag", f"adc_alert_{origin.group_id}"),
        origin=origin,
        channel=data["channel"],
        acknowledgement_label=data["acknowledgement_label"],
        clear_on_expiry=data["clear_on_expiry"],
        expires_after=data["expires_after"].total_seconds()
        if "expires_after" in data
        else None,
        resume_after_restart=data["resume_after_restart"],
        escalation_channel=data.get("escalation_channel"),
        escalation_speech=data["escalation_speech"],
        snooze_duration=data["snooze_duration"].total_seconds()
        if data.get("snooze_duration")
        else None,
        snooze_label=data.get("snooze_label"),
        backup_targets=backups,
        backup_after=data.get("backup_after", data["max_attempts"] - 1)
        if backups
        else 0,
        group=ResponseGroup(origin.group_id)
        if data["first_response_wins"] or backups
        else None,
        repeat_interval=data["repeat_interval"].total_seconds(),
        max_attempts=data["max_attempts"],
    )
    manager = get_notification_manager(hass, partial(_async_send, hass))
    retries = await _dispatch_alerts(manager, targets, options, devices)
    fallback = not any(item["dispatched"] for item in devices)
    if fallback and backups:
        await _start_fallback(manager, options, origin, devices)
    await _schedule_primary_retries(manager, retries, origin)
    if not any(item["dispatched"] or item.get("retry_scheduled") for item in devices):
        if not devices:
            raise HomeAssistantError("No primary or backup recipient is available")
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dispatch_failed",
            translation_placeholders={"devices": _failure_device_names(devices)},
        )
    return {
        "devices": devices,
        "tag": options.tag,
        "group_id": origin.group_id,
        **(
            {
                "escalated": True,
                "escalation_reason": reason or "dispatch_failed",
            }
            if fallback
            else {}
        ),
        **({"backup_errors": backup_errors} if backup_errors else {}),
        **(
            {"backup_device_ids": [target.device_id for target in backups]}
            if backups
            else {}
        ),
    }


async def _async_list_active_alerts(
    hass: HomeAssistant, _call: ServiceCall
) -> dict[str, Any]:
    """List unacknowledged alerts, including retained buttons after expiry."""
    manager = get_notification_manager(hass, partial(_async_send, hass))
    records = await manager.async_alert_records()
    alerts = [
        describe_alert(item, manager.acknowledgements.get(item.key)) for item in records
    ]
    return {"count": len(alerts), "alerts": alerts}


async def _async_stop_notify_until_acknowledged(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """Stop a precise alert, preserving the original presence snapshot."""
    data = dict(call.data)
    manager = get_notification_manager(hass, partial(_async_send, hass))
    records = await manager.async_alert_records()
    if call.service != SERVICE_STOP_ALL_ALERTS:
        current = set()
        if data.get("tag"):
            # Registry entries may be gone. Still check the original selection.
            with suppress(vol.Invalid):
                current.update(notification_recipients(hass, dict(data)))
        records = include_dependent_backups(
            records, select_alerts(records, data, current)
        )
    stops = [(item.target, item.tag, item.session_id) for item in records]
    stopped = await manager.async_stop_alerts(stops)
    return {
        "devices": [
            {
                "device_id": target.device_id,
                "device_name": target.device_name,
                "tag": tag,
                "session_id": sid,
                "stop_requested": True,
                "active_session_stopped": was_active,
            }
            for (target, tag, sid), was_active in zip(stops, stopped, strict=True)
        ]
    }


async def _async_handle(
    hass: HomeAssistant, builder: PayloadBuilder, call: ServiceCall
) -> None:
    """Validate all devices, build once, and dispatch independently."""
    data = dict(call.data)
    device_ids = (
        notification_recipients(hass, data)
        if call.service == SERVICE_CLEAR_NOTIFICATION
        else data.pop(ATTR_DEVICE_ID)
    )
    targets, resolution_failures = _resolve_targets_independently(hass, device_ids)
    try:
        notify_payload = builder(data)
    except vol.Invalid as err:
        raise ServiceValidationError(str(err)) from err

    sender = partial(_async_send, hass)
    if notify_payload["message"] == "clear_notification":
        sender = get_notification_manager(hass, sender).async_send_notification
    results = await asyncio.gather(
        *(sender(target, notify_payload) for target in targets),
        return_exceptions=True,
    )
    _check_dispatch(notify_payload["message"], targets, results, resolution_failures)


def _check_dispatch(
    message: str,
    targets: list[AndroidTarget],
    results: list[Any],
    resolution_failures: list[dict[str, Any]],
) -> None:
    """Report partial failures and fail the action if no device received a dispatch."""
    dispatch_failures = _result_failures(targets, results)
    failures = resolution_failures + dispatch_failures
    if failures and len(dispatch_failures) == len(targets):
        device_names = _failure_device_names(failures)
        _LOGGER.warning(
            "Android command %s failed for %s",
            message,
            device_names,
        )
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dispatch_failed",
            translation_placeholders={"devices": device_names},
        )
    _log_partial_failures(f"Android command {message}", failures)


def _percentage(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise vol.Invalid("Use a whole percentage from 0 to 100")
    try:
        number = float(value)
    except (ValueError, OverflowError) as err:
        raise vol.Invalid("Use a whole percentage from 0 to 100") from err
    if not number.is_integer() or not 0 <= number <= MAX_PERCENTAGE:
        raise vol.Invalid("Use a whole percentage from 0 to 100")
    return int(number)


async def _async_set_volume(hass: HomeAssistant, call: ServiceCall) -> None:
    """Resolve stream limits separately for each targeted device."""
    targets, failures = _resolve_targets_independently(hass, call.data[ATTR_DEVICE_ID])
    stream = call.data["stream"]

    async def send(target: AndroidTarget) -> None:
        level = (
            call.data["level"]
            if "level" in call.data
            else volume_level(hass, target, stream, call.data["percentage"])
        )
        await _async_send(
            hass,
            target,
            payload(
                "command_volume_level",
                {"command": level, "media_stream": VOLUME_STREAMS[stream]},
            ),
        )

    await _async_send_per_target("command_volume_level", targets, send, failures)


async def _async_send_per_target(
    command: str,
    targets: list[AndroidTarget],
    send: Callable[[AndroidTarget], Awaitable[None]],
    failures: list[dict[str, Any]],
) -> None:
    """One unavailable sensor must not interrupt other devices."""
    results = await asyncio.gather(
        *(send(target) for target in targets), return_exceptions=True
    )
    if len(results) == 1 and isinstance(results[0], ServiceValidationError):
        raise results[0]
    _check_dispatch(command, targets, results, failures)


async def _async_handle_with_response(
    hass: HomeAssistant, builder: PayloadBuilder, call: ServiceCall
) -> dict[str, Any]:
    """Build a friendly command and return dispatch-only response data."""
    data = dict(call.data)
    targets, resolution_failures = _resolve_targets_independently(
        hass, data.pop(ATTR_DEVICE_ID)
    )
    try:
        notify_payload = builder(data)
    except vol.Invalid as err:
        raise ServiceValidationError(str(err)) from err
    return await _async_dispatch_with_response(
        partial(_async_send, hass), targets, notify_payload, resolution_failures
    )


async def _async_find_phone(hass: HomeAssistant, call: ServiceCall) -> None:
    """Start independent, bounded Find Phone sessions for selected devices."""
    data = dict(call.data)
    targets, resolution_failures = _resolve_targets_independently(
        hass, data.pop(ATTR_DEVICE_ID)
    )
    options = FindPhoneOptions(
        wake_screen=data["wake_screen"],
        flashlight=data["flashlight"],
        turn_off_flashlight=data["turn_off_flashlight"],
        sound_mode=data["sound_mode"],
        message=data["message"],
        repeat=data["repeat"],
        max_attempts=data["max_attempts"],
        repeat_interval=data["repeat_interval"].total_seconds(),
        show_stop_action=data["show_stop_action"],
        stop_when_unlocked=data["stop_when_unlocked"],
    )
    manager = get_find_phone_manager(hass, partial(_async_send, hass))
    results = await asyncio.gather(
        *(manager.async_start(target, options) for target in targets),
        return_exceptions=True,
    )
    dispatch_failures = _result_failures(targets, results)
    failures = resolution_failures + dispatch_failures
    if failures and len(dispatch_failures) == len(targets):
        device_names = _failure_device_names(failures)
        _LOGGER.warning("Find Phone could not start for %s", device_names)
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dispatch_failed",
            translation_placeholders={"devices": device_names},
        )
    _log_partial_failures("Find Phone", failures)


async def _async_stop_find_phone(hass: HomeAssistant, call: ServiceCall) -> None:
    """Stop selected sessions and perform best-effort phone-side cleanup."""
    data = dict(call.data)
    targets, resolution_failures = _resolve_targets_independently(
        hass, data.pop(ATTR_DEVICE_ID)
    )
    manager = get_find_phone_manager(hass, partial(_async_send, hass))
    results = await asyncio.gather(
        *(
            manager.async_stop(
                target,
                turn_off_flashlight=data["turn_off_flashlight"],
            )
            for target in targets
        ),
        return_exceptions=True,
    )
    stop_failures = _result_failures(targets, results)
    failures = resolution_failures + stop_failures
    if len(stop_failures) == len(targets):
        device_names = _failure_device_names(failures)
        _LOGGER.warning("Stop Find Phone failed for %s", device_names)
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="dispatch_failed",
            translation_placeholders={"devices": device_names},
        )
    _log_partial_failures("Stop Find Phone", failures)


async def _async_check_device(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """Return compatibility facts without sending anything to the device."""
    return inspect_mobile_app_device(hass, call.data[ATTR_DEVICE_ID])


def _register_find_phone_services(hass: HomeAssistant) -> None:
    """Register Find Phone actions and initialize their event manager."""
    get_find_phone_manager(hass, partial(_async_send, hass))
    _register_action(
        hass,
        SERVICE_FIND_PHONE,
        partial(_async_find_phone, hass),
        schema=_schema(
            {
                vol.Optional("wake_screen", default=True): cv.boolean,
                vol.Optional("flashlight", default=False): cv.boolean,
                vol.Optional("turn_off_flashlight", default=False): cv.boolean,
                vol.Optional("sound_mode", default="ringtone"): vol.In(
                    {"ringtone", "tts"}
                ),
                vol.Optional("message", default="Finding phone"): _non_empty,
                vol.Optional("repeat", default=True): cv.boolean,
                vol.Optional(
                    "max_attempts", default=DEFAULT_FIND_PHONE_MAX_ATTEMPTS
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(
                        min=MIN_FIND_PHONE_ATTEMPTS,
                        max=MAX_FIND_PHONE_ATTEMPTS,
                    ),
                ),
                vol.Optional(
                    "repeat_interval",
                    default={"seconds": DEFAULT_FIND_PHONE_REPEAT_INTERVAL},
                ): _find_phone_repeat_interval,
                vol.Optional("show_stop_action", default=True): cv.boolean,
                vol.Optional("stop_when_unlocked", default=True): cv.boolean,
            }
        ),
    )
    _register_action(
        hass,
        SERVICE_STOP_FIND_PHONE,
        partial(_async_stop_find_phone, hass),
        schema=_schema(
            {vol.Optional("turn_off_flashlight", default=False): cv.boolean}
        ),
    )


def _register_notification_services(hass: HomeAssistant) -> None:
    """Register curated notification actions and their shared manager."""
    get_notification_manager(hass, partial(_async_send, hass))
    appearance = {
        vol.Optional("click_action"): _non_empty,
        vol.Optional("group"): _non_empty,
        vol.Optional("color"): _non_empty,
        vol.Optional("icon"): _non_empty,
        vol.Optional("persistent"): cv.boolean,
        vol.Optional("alert_once"): cv.boolean,
        vol.Optional("countdown"): _duration,
        vol.Optional("when"): vol.Coerce(int),
        vol.Optional("when_relative"): cv.boolean,
        vol.Optional("chronometer"): cv.boolean,
        vol.Optional("data"): dict,
        vol.Optional("sticky", default=False): cv.boolean,
        vol.Optional("timeout"): vol.All(vol.Coerce(int), vol.Range(min=1, max=86400)),
        vol.Optional("show_in_android_auto", default=False): cv.boolean,
        vol.Optional("confirm_delivery", default=False): cv.boolean,
    }
    presentation_fields = appearance | {
        vol.Optional("channel"): _non_empty,
        vol.Optional("importance"): vol.In({"min", "low", "default", "high", "max"}),
    }
    common_fields = presentation_fields | {
        vol.Optional("expires_after"): _expires_after,
        vol.Optional("title", default=""): cv.string,
        vol.Required("message"): _notification_message,
        vol.Optional("tag"): _non_empty,
    }
    _register_action(
        hass,
        SERVICE_NOTIFY,
        partial(_async_notification, hass),
        schema=_recipient_schema(common_fields),
        supports_response=SupportsResponse.OPTIONAL,
    )
    urgent_fields = appearance | {
        vol.Optional("expires_after"): _expires_after,
        vol.Optional("title", default=""): cv.string,
        vol.Required("message"): _notification_message,
        vol.Optional("tag"): _non_empty,
        vol.Optional("channel", default="Urgent"): _non_empty,
        vol.Optional("importance", default="high"): vol.In({"default", "high", "max"}),
    }
    _register_action(
        hass,
        SERVICE_NOTIFY_URGENT,
        partial(_async_notification, hass),
        schema=_recipient_schema(urgent_fields),
        supports_response=SupportsResponse.OPTIONAL,
    )
    _register_action(
        hass,
        SERVICE_TEST_PHONE,
        partial(_async_test_phone, hass),
        schema=_recipient_schema({vol.Optional("timeout", default=20): _wait_duration}),
        supports_response=SupportsResponse.ONLY,
    )
    _register_action(
        hass,
        SERVICE_ASK_AND_WAIT,
        partial(_async_ask_and_wait, hass),
        schema=_recipient_schema(
            {
                **{
                    key: validator
                    for key, validator in presentation_fields.items()
                    if key.schema not in {"timeout", "confirm_delivery"}
                },
                vol.Required("title"): _non_empty,
                vol.Required("message"): _notification_message,
                vol.Optional("tag"): _non_empty,
                vol.Optional("answer_type", default="yes_no"): vol.In(
                    {"yes_no", "text", "choice"}
                ),
                vol.Optional("choices"): validate_actions,
                vol.Optional("yes_label", default="Yes"): _action_label,
                vol.Optional("no_label", default="No"): _action_label,
                vol.Optional("reply_label", default="Reply"): _action_label,
                vol.Optional("timeout", default=60): _wait_duration,
                vol.Optional("require_unlock", default=False): cv.boolean,
                vol.Optional("confirm_delivery", default=True): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    prompt_base = presentation_fields | {
        vol.Optional("first_response_wins", default=False): cv.boolean,
        vol.Required("title"): _non_empty,
        vol.Required("message"): _notification_message,
        vol.Optional("tag"): _non_empty,
        vol.Optional("require_unlock", default=False): cv.boolean,
    }
    for name, extra in (
        (SERVICE_PROMPT, {vol.Required("actions"): validate_actions}),
        (
            SERVICE_ASK_YES_NO,
            {
                vol.Optional("yes_label", default="Yes"): _action_label,
                vol.Optional("no_label", default="No"): _action_label,
            },
        ),
        (
            SERVICE_ASK_CHOICE,
            {
                vol.Optional("choices"): validate_actions,
                **{
                    vol.Optional(f"choice_{number}_{part}"): _action_label
                    if part == "label"
                    else action_id_string
                    for number in range(1, 4)
                    for part in ("label", "id")
                },
            },
        ),
        (
            SERVICE_ASK_TEXT,
            {
                vol.Optional("reply_label", default="Reply"): _action_label,
                vol.Optional("allow_multiple_replies", default=False): cv.boolean,
            },
        ),
    ):
        _register_action(
            hass,
            name,
            partial(_async_prompt, hass),
            schema=_recipient_schema(prompt_base | extra),
            supports_response=SupportsResponse.OPTIONAL,
        )
    progress_fields = presentation_fields | {
        vol.Optional("title", default=""): cv.string,
        vol.Required("message"): _notification_message,
        vol.Required("tag"): _non_empty,
        vol.Optional("current"): vol.Coerce(int),
        vol.Optional("maximum"): vol.Coerce(int),
        vol.Optional("indeterminate", default=False): cv.boolean,
    }
    image_fields = presentation_fields | {
        vol.Optional("title", default=""): cv.string,
        vol.Required("message"): _notification_message,
        vol.Optional("tag"): _non_empty,
        vol.Required("image"): _non_empty,
    }
    live_fields = presentation_fields | {
        vol.Required("title"): _non_empty,
        vol.Required("message"): _notification_message,
        vol.Required("tag"): _live_update_tag,
        vol.Optional("current"): vol.Coerce(int),
        vol.Optional("maximum"): vol.Coerce(int),
        vol.Optional("critical_text"): cv.string,
    }
    for name, fields in (
        (SERVICE_NOTIFY_PROGRESS, progress_fields),
        (SERVICE_NOTIFY_IMAGE, image_fields),
        (SERVICE_NOTIFY_LIVE_UPDATE, live_fields),
    ):
        _register_action(
            hass,
            name,
            partial(_async_notification, hass),
            schema=_recipient_schema(fields),
            supports_response=SupportsResponse.OPTIONAL,
        )
    _register_action(
        hass,
        SERVICE_NOTIFY_UNTIL_ACKNOWLEDGED,
        partial(_async_notify_until_acknowledged, hass),
        schema=_recipient_schema(
            {
                vol.Required("title"): _non_empty,
                vol.Required("message"): _notification_message,
                vol.Optional("tag"): _non_empty,
                vol.Optional("resume_after_restart", default=False): cv.boolean,
                vol.Optional("clear_on_expiry", default=False): cv.boolean,
                vol.Optional("expires_after"): _alert_delivery_window,
                vol.Optional("first_response_wins", default=False): cv.boolean,
                vol.Optional("backup_person"): vol.All(
                    cv.entities_domain("person"), vol.Length(min=1)
                ),
                vol.Optional("backup_device_id"): _device_ids,
                vol.Optional("backup_after"): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=MAX_ACK_ATTEMPTS - 1)
                ),
                vol.Optional("escalation_channel"): _non_empty,
                vol.Optional("snooze_duration"): _ack_repeat_interval,
                vol.Optional("snooze_label"): _action_label,
                vol.Optional("escalation_speech", default=False): cv.boolean,
                vol.Optional(
                    "channel", default=DEFAULT_ACK_NOTIFICATION_CHANNEL
                ): _non_empty,
                vol.Optional(
                    "acknowledgement_label", default="Acknowledge"
                ): _action_label,
                vol.Optional(
                    "repeat_interval",
                    default={"seconds": DEFAULT_ACK_REPEAT_INTERVAL},
                ): _ack_repeat_interval,
                vol.Optional("max_attempts", default=DEFAULT_ACK_MAX_ATTEMPTS): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=MIN_ACK_ATTEMPTS, max=MAX_ACK_ATTEMPTS),
                ),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    _register_action(
        hass,
        SERVICE_LIST_ACTIVE_ALERTS,
        partial(_async_list_active_alerts, hass),
        schema=vol.Schema({}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.ONLY,
    )
    _register_action(
        hass,
        SERVICE_STOP_ALL_ALERTS,
        partial(_async_stop_notify_until_acknowledged, hass),
        schema=vol.Schema({}, extra=vol.PREVENT_EXTRA),
        supports_response=SupportsResponse.OPTIONAL,
    )
    _register_action(
        hass,
        SERVICE_STOP_NOTIFY_UNTIL_ACKNOWLEDGED,
        partial(_async_stop_notify_until_acknowledged, hass),
        schema=_recipient_schema(
            {
                vol.Optional("tag"): _non_empty,
                vol.Optional("session_id"): _non_empty,
                vol.Optional("group_id"): _non_empty,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )


def _register_action(
    hass: HomeAssistant,
    name: str,
    handler: Callable[[ServiceCall], Awaitable[Any]],
    *,
    schema: vol.Schema,
    supports_response: SupportsResponse = SupportsResponse.NONE,
) -> None:
    """Preserve attribution for immediate sends and inherited repeat tasks."""

    async def handle(call: ServiceCall) -> Any:
        token = DISPATCH_CONTEXT.set(call.context)
        try:
            return await handler(call)
        except vol.Invalid as err:
            raise ServiceValidationError(str(err)) from err
        finally:
            DISPATCH_CONTEXT.reset(token)

    hass.services.async_register(
        DOMAIN, name, handle, schema=schema, supports_response=supports_response
    )


def _register(
    hass: HomeAssistant,
    name: str,
    schema: vol.Schema,
    builder: PayloadBuilder,
    *,
    response: bool = False,
) -> None:
    _register_action(
        hass,
        name,
        partial(
            _async_handle_with_response if response else _async_handle,
            hass,
            builder,
        ),
        schema=schema,
        supports_response=(
            SupportsResponse.OPTIONAL if response else SupportsResponse.NONE
        ),
    )


def async_register_services(
    hass: HomeAssistant, entry: ConfigEntry | None = None
) -> None:
    """Register all friendly Android command actions."""
    if entry is not None:
        hass.data.setdefault(DOMAIN, {})[DATA_CONFIG_ENTRY] = entry
    _register(
        hass,
        SERVICE_SET_RINGER_MODE,
        _schema({vol.Required("mode"): vol.In(RINGER_MODES)}),
        lambda data: payload("command_ringer_mode", {"command": data["mode"]}),
    )
    stream = {vol.Required("stream"): vol.In(VOLUME_STREAMS)}
    _register_action(
        hass,
        SERVICE_SET_VOLUME,
        partial(_async_set_volume, hass),
        schema=vol.Any(
            _schema(
                stream
                | {vol.Required("level"): vol.All(vol.Coerce(int), vol.Range(min=0))}
            ),
            _schema(stream | {vol.Required("percentage"): _percentage}),
        ),
    )
    _register(
        hass,
        SERVICE_SET_DO_NOT_DISTURB,
        _schema({vol.Required("mode"): vol.In(DND_MODES)}),
        lambda data: payload("command_dnd", {"command": data["mode"]}),
    )
    _register_action(
        hass,
        SERVICE_MEDIA_CONTROL,
        partial(_async_media_control, hass),
        schema=_schema(
            {
                vol.Required("media_command"): vol.In(MEDIA_COMMANDS),
                vol.Optional("app"): vol.In(packages_for("media") | {"custom"}),
                vol.Optional("package_name"): _package_id,
            }
        ),
    )
    simple_messages = {
        SERVICE_STOP_TTS: "command_stop_tts",
        SERVICE_REQUEST_LOCATION_UPDATE: "request_location_update",
        SERVICE_UPDATE_SENSORS: "command_update_sensors",
    }
    for service_name, message in simple_messages.items():
        _register(
            hass, service_name, _schema(), lambda _data, msg=message: payload(msg)
        )

    _register(
        hass,
        SERVICE_TURN_SCREEN_ON,
        _schema({vol.Optional("keep_screen_on"): cv.boolean}),
        lambda data: payload(
            "command_screen_on",
            {"command": "keep_screen_on" if data["keep_screen_on"] else "reset"}
            if "keep_screen_on" in data
            else None,
        ),
    )
    _register(
        hass,
        SERVICE_SET_SCREEN_BRIGHTNESS,
        vol.Any(
            _schema(
                {
                    vol.Required("brightness"): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=100)
                    )
                }
            ),
            _schema(
                {
                    vol.Required("level"): vol.All(
                        vol.Coerce(int), vol.Range(min=0, max=255)
                    )
                }
            ),
        ),
        _screen_brightness_builder,
    )
    _register(
        hass,
        SERVICE_SET_SCREEN_TIMEOUT,
        _schema({vol.Required("duration"): _duration}),
        lambda data: screen_timeout_payload(data["duration"]),
    )
    for name, message in {
        SERVICE_SET_AUTO_BRIGHTNESS: "command_auto_screen_brightness",
        SERVICE_SET_FLASHLIGHT: "command_flashlight",
        SERVICE_SET_BLUETOOTH: "command_bluetooth",
        SERVICE_SET_BLE_TRANSMITTER: "command_ble_transmitter",
        SERVICE_SET_BEACON_MONITOR: "command_beacon_monitor",
        SERVICE_SET_WAKE_WORD_DETECTION: "command_wake_word_detection",
    }.items():
        _register(
            hass,
            name,
            _schema({vol.Required("enabled"): cv.boolean}),
            lambda data, msg=message: toggle_payload(msg, data["enabled"]),
        )

    _register(
        hass,
        SERVICE_OPEN_WEBVIEW,
        _schema({vol.Optional("path", default=""): cv.string}),
        lambda data: payload("command_webview", {"command": data["path"]}),
    )
    _register(
        hass,
        SERVICE_CONFIGURE_BLE_TRANSMITTER,
        _schema(
            {
                vol.Required("setting"): vol.In(BLE_SETTINGS),
                vol.Required("value"): vol.Any(str, int),
            }
        ),
        _ble_builder,
    )
    for service_name, setting, field, validator in (
        (
            SERVICE_SET_BLE_ADVERTISE_MODE,
            "advertise_mode",
            "mode",
            vol.In({"low_latency", "balanced", "low_power"}),
        ),
        (
            SERVICE_SET_BLE_TRANSMIT_POWER,
            "transmit_power",
            "power",
            vol.In({"high", "medium", "low", "ultra_low"}),
        ),
        (SERVICE_SET_BLE_UUID, "uuid", "uuid", _non_empty),
        (
            SERVICE_SET_BLE_MAJOR,
            "major",
            "major",
            vol.All(vol.Coerce(int), vol.Range(min=0, max=65535)),
        ),
        (
            SERVICE_SET_BLE_MINOR,
            "minor",
            "minor",
            vol.All(vol.Coerce(int), vol.Range(min=0, max=65535)),
        ),
        (
            SERVICE_SET_BLE_MEASURED_POWER,
            "measured_power",
            "measured_power",
            vol.All(vol.Coerce(int), vol.Range(min=-127, max=-1)),
        ),
    ):
        _register(
            hass,
            service_name,
            _schema({vol.Required(field): validator}),
            _dedicated_ble_builder(setting, field),
        )
    _register(
        hass,
        SERVICE_SET_HIGH_ACCURACY_MODE,
        _schema({vol.Required("mode"): vol.In(HIGH_ACCURACY_MODES)}),
        _high_accuracy_builder,
    )
    _register(
        hass,
        SERVICE_SET_HIGH_ACCURACY_INTERVAL,
        _schema({vol.Required("interval"): vol.All(vol.Coerce(int), vol.Range(min=5))}),
        _high_accuracy_interval_builder,
    )
    _register(
        hass,
        SERVICE_SET_ALARM,
        _schema(
            {
                vol.Required("alarm_time"): cv.time,
                vol.Optional("label"): cv.string,
                vol.Optional("repeat"): vol.All(
                    cv.ensure_list, [vol.In(WEEKDAY_NUMBERS)]
                ),
                vol.Optional("vibrate"): cv.boolean,
                vol.Optional("ringtone", default="default"): vol.In(
                    {"default", "silent", "custom"}
                ),
                vol.Optional("ringtone_uri"): cv.string,
                vol.Optional("skip_ui", default=False): cv.boolean,
            }
            | _clock_fields()
        ),
        set_alarm_payload,
    )
    _register(
        hass,
        SERVICE_DISMISS_ALARM,
        _schema(
            {
                vol.Required("alarm"): vol.In(ALARM_SEARCH_MODES),
                vol.Optional("alarm_time"): cv.time,
                vol.Optional("alarm_label"): cv.string,
            }
            | _clock_fields()
        ),
        dismiss_alarm_payload,
    )
    _register(
        hass,
        SERVICE_SNOOZE_ALARM,
        _schema({vol.Optional("duration"): _duration} | _clock_fields()),
        snooze_alarm_payload,
    )
    _register(
        hass,
        SERVICE_SHOW_ALARMS,
        _schema(_clock_fields()),
        show_alarms_payload,
    )
    _register(
        hass,
        SERVICE_SET_TIMER,
        _schema(
            {
                vol.Required("duration"): _duration,
                vol.Optional("label"): cv.string,
                vol.Optional("skip_ui", default=False): cv.boolean,
            }
            | _clock_fields()
        ),
        set_timer_payload,
    )
    _register(
        hass,
        SERVICE_DISMISS_EXPIRED_TIMERS,
        _schema(_clock_fields()),
        dismiss_expired_timers_payload,
    )
    _register(
        hass,
        SERVICE_SHOW_TIMERS,
        _schema(_clock_fields()),
        show_timers_payload,
    )
    _register(
        hass,
        SERVICE_LAUNCH_APP,
        _schema(
            {
                vol.Optional("app"): vol.In(set(COMMON_APPS) | {"custom"}),
                vol.Optional("package_name"): _package_id,
            }
        ),
        lambda data: payload(
            "command_launch_app", {"package_name": resolve_launch_package(data)}
        ),
    )
    intent_fields = {
        vol.Required("intent_action"): _non_empty,
        vol.Optional("class_name"): cv.string,
        vol.Optional("extras"): cv.string,
        vol.Optional("structured_extras", default=[]): [dict],
    }
    _register(
        hass,
        SERVICE_LAUNCH_ACTIVITY,
        _schema(
            intent_fields
            | {
                vol.Optional("package_name"): cv.string,
                vol.Optional("uri"): cv.string,
                vol.Optional("mime_type"): cv.string,
            }
        ),
        _activity_builder,
    )
    _register(
        hass,
        SERVICE_SEND_BROADCAST_INTENT,
        _schema(intent_fields | {vol.Required("package_name"): _non_empty}),
        _broadcast_builder,
    )
    _register(
        hass,
        SERVICE_SET_APP_LOCK,
        _schema(
            {
                vol.Optional("app_lock_enabled"): cv.boolean,
                vol.Optional("app_lock_timeout"): vol.All(
                    vol.Coerce(int), vol.Range(min=0)
                ),
                vol.Optional("home_bypass_enabled"): cv.boolean,
            }
        ),
        lambda data: payload("command_app_lock", _app_lock_data(data)),
    )
    _register(
        hass,
        SERVICE_SET_PERSISTENT_CONNECTION,
        _schema({vol.Required("mode"): vol.In(PERSISTENT_MODES)}),
        lambda data: payload(
            "command_persistent_connection", {"persistent": data["mode"]}
        ),
    )
    _register(
        hass,
        SERVICE_CLEAR_NOTIFICATION,
        _recipient_schema({vol.Required("tag"): _non_empty}),
        lambda data: payload(
            "clear_notification", {**CLEAR_DELIVERY, "tag": data["tag"]}
        ),
    )
    _register(
        hass,
        SERVICE_REMOVE_NOTIFICATION_CHANNEL,
        _schema({vol.Required("channel"): _non_empty}),
        lambda data: payload("remove_channel", {"channel": data["channel"]}),
    )
    _register(
        hass,
        SERVICE_SEND_COMMAND,
        _schema(
            {
                vol.Required("command"): _non_empty,
                vol.Optional("data", default={}): dict,
            }
        ),
        lambda data: raw_payload(data["command"], data["data"]),
    )
    _register_notification_services(hass)
    _register_send_to_phone_services(hass)


def _register_send_to_phone_services(hass: HomeAssistant) -> None:
    """Register friendly open, share, map, and navigation actions."""
    _register(
        hass,
        SERVICE_OPEN_URL,
        _schema(
            {
                vol.Required("url"): _non_empty,
                vol.Optional("app"): vol.In(packages_for("browser") | {"custom"}),
                vol.Optional("package_name"): _package_id,
            }
        ),
        open_url_payload,
    )
    _register(
        hass,
        SERVICE_SHARE_TEXT,
        _schema(
            {
                vol.Required("text"): _non_empty,
                vol.Optional("subject", default=""): cv.string,
            }
        ),
        share_text_payload,
        response=True,
    )
    _register(
        hass,
        SERVICE_SHARE_URL,
        _schema(
            {
                vol.Required("url"): _non_empty,
                vol.Optional("text", default=""): cv.string,
                vol.Optional("subject", default=""): cv.string,
            }
        ),
        share_url_payload,
        response=True,
    )
    location_fields = {
        vol.Optional("location"): cv.string,
        vol.Optional("latitude"): vol.Coerce(float),
        vol.Optional("longitude"): vol.Coerce(float),
        vol.Optional("label"): cv.string,
        vol.Optional("provider", default="default"): vol.In(
            {"default", "google_maps", "waze"}
        ),
    }
    _register(hass, SERVICE_SHOW_MAP, _schema(location_fields), show_map_payload)
    _register(
        hass,
        SERVICE_NAVIGATE_TO,
        _schema(
            location_fields
            | {
                vol.Optional("travel_mode", default="default"): vol.In(
                    {"default", "driving", "walking", "bicycling", "transit"}
                )
            }
        ),
        navigate_payload,
    )
    _register(
        hass,
        SERVICE_DIAL_NUMBER,
        _schema({vol.Required("phone_number"): _non_empty}),
        dial_payload,
    )
    _register(
        hass,
        SERVICE_COMPOSE_SMS,
        _schema(
            {
                vol.Optional("recipient", default=""): cv.string,
                vol.Optional("message", default=""): cv.string,
            }
        ),
        sms_payload,
    )
    _register(
        hass,
        SERVICE_COMPOSE_EMAIL,
        _schema(
            {
                vol.Optional("to", default=[]): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("cc", default=[]): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("bcc", default=[]): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("subject", default=""): cv.string,
                vol.Optional("body", default=""): cv.string,
            }
        ),
        email_payload,
    )
    _register(
        hass,
        SERVICE_CREATE_CALENDAR_EVENT,
        _schema(
            {
                vol.Required("title"): _non_empty,
                vol.Required("start"): cv.datetime,
                vol.Required("end"): cv.datetime,
                vol.Optional("all_day", default=False): cv.boolean,
                vol.Optional("location"): cv.string,
                vol.Optional("description"): cv.string,
                vol.Optional("attendees"): vol.All(cv.ensure_list, [cv.string]),
            }
        ),
        calendar_payload,
    )
    _register(
        hass,
        SERVICE_WEB_SEARCH,
        _schema({vol.Required("query"): _non_empty}),
        web_search_payload,
    )
    _register(
        hass,
        SERVICE_OPEN_SETTINGS,
        _schema({vol.Required("page"): vol.In(SETTINGS)}),
        settings_payload,
    )
    _register(
        hass,
        SERVICE_OPEN_APP_SETTINGS,
        _schema(
            {
                vol.Required("page"): vol.In(APP_SETTINGS),
                vol.Optional("app"): vol.In(set(COMMON_APPS) | {"custom"}),
                vol.Optional("package_name"): _package_id,
            }
        ),
        app_settings_payload,
    )
    _register(hass, SERVICE_OPEN_CAMERA, _schema(), lambda _data: camera_payload())
    _register(
        hass,
        SERVICE_OPEN_VIDEO_CAMERA,
        _schema(),
        lambda _data: camera_payload(video=True),
    )
    _register(
        hass,
        SERVICE_OPEN_ENTITY,
        _schema({vol.Required("entity_id"): cv.entity_id}),
        lambda data: payload(
            "command_webview", {"command": f"entityId:{data['entity_id']}"}
        ),
    )
    _register_find_phone_services(hass)
    _register(
        hass,
        SERVICE_SPEAK,
        _schema(
            {
                vol.Required("message"): _non_empty,
                vol.Optional("playback_mode", default="normal"): vol.In(
                    TTS_PLAYBACK_MODES
                ),
            }
        ),
        lambda data: tts_payload(data["message"], data["playback_mode"]),
    )
    _register_action(
        hass,
        SERVICE_CHECK_DEVICE,
        partial(_async_check_device, hass),
        schema=vol.Schema(
            {vol.Required(ATTR_DEVICE_ID): _non_empty}, extra=vol.PREVENT_EXTRA
        ),
        supports_response=SupportsResponse.ONLY,
    )


async def async_unregister_services(hass: HomeAssistant) -> None:
    """Unregister integration actions."""
    for service in list(hass.services.async_services().get(DOMAIN, {})):
        hass.services.async_remove(DOMAIN, service)
    # Both managers must reject queued work while either drains in-flight sends.
    await asyncio.gather(
        async_remove_find_phone_manager(hass),
        async_remove_notification_manager(hass),
    )
    hass.data.pop(DOMAIN, None)
