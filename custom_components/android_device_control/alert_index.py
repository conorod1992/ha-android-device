"""Select and describe alerts without exposing message content or routing secrets."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .recipients import recipient_key

if TYPE_CHECKING:
    from .sessions import AcknowledgementSession, StaleAcknowledgement


def select_alerts(
    records: list[StaleAcknowledgement], data: dict[str, Any], current: set[str]
) -> list[StaleAcknowledgement]:
    """Require identity, then match the original selection or its current members."""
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
    if not data.get("tag"):
        raise vol.Invalid("Specify a tag, group ID or session ID to stop an alert")
    selection = recipient_key(data)
    return [
        item
        for item in records
        if item.tag == data["tag"]
        and (
            (item.origin and item.origin.selection == selection)
            or item.target.device_id in current
        )
    ]


def include_dependent_backups(
    records: list[StaleAcknowledgement], selected: list[StaleAcknowledgement]
) -> list[StaleAcknowledgement]:
    """End escalation when the last primary is stopped."""
    ids = {item.session_id for item in selected}
    groups = {
        item.group_id for item in selected if item.origin and not item.origin.backup
    }
    for item in records:
        if item.session_id not in ids and item.origin and not item.origin.backup:
            groups.discard(item.group_id)
    return selected + [
        item
        for item in records
        if item.session_id not in ids
        and item.group_id in groups
        and item.origin
        and item.origin.backup
    ]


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
