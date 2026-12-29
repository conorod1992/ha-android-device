"""Select and describe alerts without exposing message content or routing secrets."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .const import DEFAULT_ACK_NOTIFICATION_TAG
from .recipients import recipient_key

if TYPE_CHECKING:
    from .sessions import AcknowledgementSession, StaleAcknowledgement


def _matches_tag(record: StaleAcknowledgement, tag: str | None) -> bool:
    if tag:
        return record.tag == tag
    if record.origin:
        return record.origin.generated_tag
    return record.tag == DEFAULT_ACK_NOTIFICATION_TAG


def select_alerts(
    records: list[StaleAcknowledgement], data: dict[str, Any]
) -> list[StaleAcknowledgement]:
    """Resolve ID or original selection without widening a stop to new arrivals."""
    group = data.get("group_id")
    session = data.get("session_id")
    explicit = data.get("device_id")
    dynamic = any(data.get(k) for k in ("person_entity_id", "area_id", "home_only"))
    if group or session:
        if (group and session) or explicit or dynamic or data.get("tag"):
            raise vol.Invalid("Use a session ID or group ID alone to stop an alert")
        if session:
            return [item for item in records if item.session_id == session]
        return [item for item in records if item.group_id == group]
    if not explicit and not dynamic:
        raise vol.Invalid("Choose recipients, a session ID or a group ID")
    selection = recipient_key(data)
    matches = [
        item
        for item in records
        if _matches_tag(item, data.get("tag"))
        and (
            (item.origin and item.origin.selection == selection)
            or (not dynamic and item.target.device_id in explicit)
        )
    ]
    if not data.get("tag") and len({item.tag for item in matches}) > 1:
        raise vol.Invalid(
            "Several alerts match. Use list_active_alerts and choose a tag, "
            "session ID or group ID."
        )
    return matches


def _utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def describe_alert(
    record: StaleAcknowledgement, active: AcknowledgementSession | None
) -> dict[str, Any]:
    """Return user-facing metadata. Never include a token, webhook or message."""
    result = {
        "device_id": record.target.device_id,
        "device_name": record.target.device_name,
        "tag": record.tag,
        "session_id": record.session_id,
        "group_id": record.group_id,
        "attempts": record.attempts_sent,
        "started_at": _utc(record.created_at),
        "backup": bool(record.origin and record.origin.backup),
        "status": "retained",
        "next_attempt_at": None,
        "expires_at": None,
    }
    if active and active.session_id == record.session_id:
        options = active.options
        result.update(
            status="repeating"
            if active.next_slot < options.max_attempts
            else "waiting",
            max_attempts=options.max_attempts,
            expires_at=_utc(active.expires_at),
        )
        if (
            active.next_slot < options.max_attempts
            and active.next_due < active.expires_at
        ):
            result["next_attempt_at"] = _utc(active.next_due)
        if options.backup_targets and options.group:
            result["backup_count"] = len(options.backup_targets)
            result["backup_after"] = options.backup_after
            result["backup_started"] = options.group.backup_started
        if active.snoozed:
            result["status"] = "snoozed"
            result["snoozed_until"] = _utc(active.next_due)
    elif not record.attempts_sent:
        result["status"] = "sending"
    return result
