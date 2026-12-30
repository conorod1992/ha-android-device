"""Build Android notification payloads and validate Companion options."""

from __future__ import annotations

import json
import re
from typing import Any

import voluptuous as vol
from homeassistant.core import Event

from .const import NOTIFICATION_CONFIRMATION_KEY

ACTION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_PROMPT_ACTIONS = 3
MAX_ACTION_TITLE_LENGTH = 80
# The official relay passes this value directly to Firebase Admin (milliseconds).
MAX_TTL_MS = 28 * 24 * 60 * 60 * 1000
URGENT_TTL_MS = 60 * 60 * 1000
CLEAR_DELIVERY = {"priority": "high", "ttl": 24 * 60 * 60 * 1000}


# FCM relay allowlists titleLocKey, which Companion leaves untouched in
# notification data. Namespace the value and continue reading v2 local receipts.
RELAY_RECEIPT_KEY = "titleLocKey"
RELAY_PREFIX = "adc:"


def receipt_fields(session_id: str) -> dict[str, Any]:
    """Carry one unique per-send identity through both push transports."""
    return {
        "confirmation": True,
        NOTIFICATION_CONFIRMATION_KEY: session_id,
        RELAY_RECEIPT_KEY: RELAY_PREFIX + session_id,
    }


def receipt_id(event: Event) -> str | None:
    """Read an unambiguous correlation on either transport."""
    local = event.data.get(NOTIFICATION_CONFIRMATION_KEY)
    remote = event.data.get(RELAY_RECEIPT_KEY)
    if isinstance(remote, str) and remote.startswith(RELAY_PREFIX):
        remote = remote.removeprefix(RELAY_PREFIX)
        if local is not None and local != remote:
            return None
        return remote
    return local if isinstance(local, str) else None


_RESERVED_DATA = {
    "actions",
    "action",
    "reply_text",
    "tag",
    "title",
    "message",
    "confirmation",
    RELAY_RECEIPT_KEY,
    "webhook_id",
    "device_id",
    "target",
    "intent_action",
    "command",
    "tts_text",
    "progress",
    "progress_max",
    "progress_indeterminate",
    "live_update",
}


def _custom_data(data: dict[str, Any]) -> dict[str, Any]:
    extra = dict(data.get("data", {}))
    for key in extra:
        if (
            not isinstance(key, str)
            or key in _RESERVED_DATA
            or key.startswith(("action_", "android_device_control_"))
        ):
            raise vol.Invalid(f"Reserved or invalid Companion data field: {key}")
    try:
        json.dumps(extra, allow_nan=False)
    except (TypeError, ValueError) as err:
        raise vol.Invalid("Companion data must contain JSON values") from err
    return extra


def presentation_data(data: dict[str, Any]) -> dict[str, Any]:
    """Merge custom Companion data without allowing session/command overrides."""
    extra = _custom_data(data)
    for key in (
        "tag",
        "channel",
        "importance",
        "timeout",
        "group",
        "color",
        "persistent",
        "alert_once",
        "when",
        "chronometer",
        "when_relative",
    ):
        if key in data:
            extra[key] = data[key]
    if data.get("click_action"):
        extra["clickAction"] = data["click_action"]
    if data.get("icon"):
        extra["notification_icon"] = data["icon"]
    if data.get("sticky"):
        extra["sticky"] = "true"
    if data.get("show_in_android_auto"):
        extra["car_ui"] = True
    _validate_presentation(extra, data)
    return extra


def _validate_presentation(extra: dict[str, Any], data: dict[str, Any]) -> None:
    if data.get("countdown"):
        if "when" in extra:
            raise vol.Invalid("Use either countdown or when")
        extra.update(
            when=data["countdown"].total_seconds(), when_relative=True, chronometer=True
        )
    if (extra.get("chronometer") or extra.get("when_relative")) and not extra.get(
        "when"
    ):
        raise vol.Invalid("A chronometer needs a nonzero timestamp or countdown")
    if extra.get("persistent") and not extra.get("tag"):
        raise vol.Invalid("A persistent notification requires a tag for clearing")
    channel = extra.get("channel")
    if extra.get("importance") in ("min", "low") and (
        not isinstance(channel, str) or channel.strip().casefold() in {"", "general"}
    ):
        raise vol.Invalid("Choose a dedicated channel for low or minimum importance")


def notification_payload(
    data: dict[str, Any], *, urgent: bool = False
) -> dict[str, Any]:
    """Build the curated Companion notification with optional advanced data."""
    result: dict[str, Any] = {"message": data["message"]}
    if title := data.get("title", "").strip():
        result["title"] = title
    notification_data = presentation_data(data)
    if data.get("confirm_delivery", False):
        notification_data["confirmation"] = True
    if duration := data.get("expires_after"):
        if "ttl" in notification_data:
            raise vol.Invalid("Use either expires_after or data.ttl")
        notification_data["ttl"] = int(duration.total_seconds() * 1000)
    if urgent:
        notification_data["priority"] = "high"
        notification_data.setdefault("ttl", URGENT_TTL_MS)
    if "ttl" in notification_data:
        ttl = notification_data["ttl"]
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, int)
            or not 0 <= ttl <= MAX_TTL_MS
        ):
            raise vol.Invalid(
                "Use an integer data.ttl in milliseconds from 0 to 2419200000"
            )
    if notification_data:
        result["data"] = notification_data
    return result


def progress_notification_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Build an official Companion progress notification."""
    result = notification_payload(data)
    notification_data = result.setdefault("data", {})
    notification_data.setdefault("alert_once", True)
    current = data.get("current")
    if current == -1:
        notification_data["progress"] = -1
        return result
    if data["indeterminate"]:
        notification_data.update(
            {"progress": 0, "progress_max": 1, "progress_indeterminate": True}
        )
    else:
        maximum = data.get("maximum")
        if current is None or maximum is None:
            raise vol.Invalid(
                "Current and maximum are required for determinate progress"
            )
        if maximum <= 0 or current < 0 or current > maximum:
            raise vol.Invalid(
                "Progress must satisfy 0 <= current <= maximum and maximum > 0"
            )
        notification_data.update({"progress": current, "progress_max": maximum})
    return result


def image_notification_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Build an official Companion image attachment notification."""
    result = notification_payload(data)
    result.setdefault("data", {})["image"] = data["image"]
    return result


def live_update_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Build the isolated Android 16 Companion Live Update payload."""
    result = notification_payload(data)
    notification_data = result.setdefault("data", {})
    notification_data.setdefault("alert_once", True)
    notification_data["live_update"] = True
    if data.get("critical_text"):
        notification_data["critical_text"] = data["critical_text"]
    current, maximum = data.get("current"), data.get("maximum")
    if (current is None) != (maximum is None):
        raise vol.Invalid("Current and maximum must be provided together")
    if current is not None and (maximum <= 0 or current < 0 or current > maximum):
        raise vol.Invalid(
            "Progress must satisfy 0 <= current <= maximum and maximum > 0"
        )
    if current is not None:
        notification_data.update({"progress": current, "progress_max": maximum})
    return result


def action_id_string(value: Any) -> str:
    """Catch unquoted YAML yes/no before string conversion loses intent."""
    if isinstance(value, bool) or value is None:
        raise vol.Invalid('Quote action IDs such as "yes" and "no" in YAML')
    return str(value).strip()


def validate_actions(value: Any) -> list[dict[str, str]]:
    """Validate friendly prompt actions and return normalized values."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_PROMPT_ACTIONS:
        raise vol.Invalid("Provide between 1 and 3 actions")
    actions: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"id", "title"}:
            raise vol.Invalid("Each action must contain only id and title")
        action_id = action_id_string(item["id"])
        title = str(item["title"]).strip()
        if ACTION_ID_PATTERN.fullmatch(action_id) is None:
            raise vol.Invalid(
                "Action IDs must be 1-64 letters, numbers, dots, dashes, or underscores"
            )
        if action_id in seen:
            raise vol.Invalid("Action IDs must be unique")
        if not title or len(title) > MAX_ACTION_TITLE_LENGTH:
            raise vol.Invalid("Action titles must be 1-80 characters")
        seen.add(action_id)
        actions.append({"id": action_id, "title": title})
    return actions
