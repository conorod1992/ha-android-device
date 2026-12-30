"""Persist bounded action identities and explicitly opted-in alert content."""

from __future__ import annotations

import asyncio
import math
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import uuid4

from .commands import RESERVED_NOTIFICATION_MESSAGES
from .const import (
    ACK_NOTIFICATION_ACTION_PREFIX,
    MAX_ACK_ATTEMPTS,
    MAX_ACK_REPEAT_INTERVAL,
    MIN_ACK_REPEAT_INTERVAL,
    SESSION_TTL,
    SNOOZE_ACTION_PREFIX,
)
from .device import AndroidTarget


@dataclass(slots=True)
class BackupPlan:
    """Original escalation schedule and devices still waiting for a send slot."""

    started_at: float
    shift: float
    remaining: int
    pending: set[str]
    launched: bool = False


@dataclass(slots=True, eq=False)
class ResponseGroup:
    """Shared across one request. A winner claims it before yielding control."""

    group_id: str = field(default_factory=lambda: uuid4().hex)
    winner: str | None = None
    transient: bool = False
    deadline: float | None = None
    backup_started: bool = False
    backup_plan: BackupPlan | None = None
    deliveries: dict[str, dict[str, Any]] = field(default_factory=dict)

    def claim(self, session_id: str) -> bool:
        """Accept exactly one answer, even with multiple concurrent targets."""
        if self.winner is not None:
            return False
        self.winner = session_id
        return True


def restore_group(
    item: dict[str, Any], groups: dict[str, ResponseGroup]
) -> ResponseGroup | None:
    """Reconnect group members across a reload."""
    key = item.get("group_id")
    if key is None:
        return None
    if not isinstance(key, str) or not key:
        raise ValueError("Invalid response group")
    return groups.setdefault(key, ResponseGroup(key))


@dataclass(slots=True)
class PromptSession:
    """Lookup information for one actionable notification."""

    session_id: str
    target: AndroidTarget
    tag: str | None
    actions_by_token: dict[str, str]
    created_at: float
    group: ResponseGroup | None = None
    text_input: bool = False
    multiple: bool = False
    sticky: bool = False
    pending: bool = False
    dispatching: bool = False
    closed: bool = False

    @property
    def display_tag(self) -> str | None:
        """Use a private replacement tag for prompts that need explicit cleanup."""
        if self.tag or not (self.text_input or self.group or self.sticky):
            return self.tag
        return f"adc_prompt_{self.session_id}"

    @property
    def persist(self) -> bool:
        """A waiting script cannot survive a restart."""
        return not (
            self.closed or (self.group and (self.group.transient or self.group.winner))
        )


@dataclass(frozen=True, slots=True)
class ConfirmationSession:
    """Minimal correlation metadata for one Companion receipt confirmation."""

    session_id: str
    target: AndroidTarget
    tag: str | None
    created_at: float
    question: ResponseGroup | None = None
    started: float = 0


@dataclass(frozen=True, slots=True)
class AlertOrigin:
    """Identify one action invocation independently of first-answer behavior."""

    group_id: str
    selection: str
    generated_tag: bool
    backup: bool = False
    immediate: bool = False

    def replaces_fallback(self, prior: AlertOrigin | None) -> bool:
        """Match a prior fallback only within the same explicit selection."""
        return bool(
            prior
            and (prior.immediate or self.immediate)
            and prior.backup
            and not prior.generated_tag
            and not self.generated_tag
            and prior.selection == self.selection
            and prior.group_id != self.group_id
        )


@dataclass(frozen=True, slots=True)
class AcknowledgementOptions:
    """Validated options for a managed notification."""

    title: str
    message: str
    tag: str
    channel: str
    acknowledgement_label: str
    repeat_interval: float
    max_attempts: int
    clear_on_expiry: bool = False
    expires_after: float | None = None
    resume_after_restart: bool = False
    escalation_channel: str | None = None
    escalation_speech: bool = False
    snooze_duration: float | None = None
    snooze_label: str | None = None
    backup_targets: tuple[AndroidTarget, ...] = ()
    backup_after: int = 0
    origin: AlertOrigin | None = None
    group: ResponseGroup | None = None


@dataclass(slots=True)
class AcknowledgementSession:
    """Runtime state for one device/tag acknowledgement session."""

    target: AndroidTarget
    session_id: str
    action_token: str
    options: AcknowledgementOptions
    stop_event: asyncio.Event
    task: asyncio.Task[None] | None = None
    attempts_sent: int = 0
    created_at: float = 0
    next_slot: int = 1
    schedule_shift: float = 0
    snoozed: bool = False
    extra_reminder: bool = False
    already_expired: bool = False
    available_snoozes: set[int] = field(default_factory=set)
    initial_error: str | None = None
    stop_requests: int = 0
    rescheduled: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def slot_limit(self) -> int:
        """Allow one promised reminder when the last push missed the phone."""
        return self.options.max_attempts + int(self.extra_reminder)

    def advance_schedule(self, now: float) -> None:
        """Skip missed attempts but honor a pending reminder after downtime."""
        if self.snoozed and self.expires_at <= now < self.created_at + SESSION_TTL:
            self.next_slot = self.slot_limit - 1
            self.schedule_shift += now - self.next_due
            return
        elapsed = (
            now - self.created_at - self.schedule_shift
        ) / self.options.repeat_interval
        self.next_slot = max(self.next_slot, int(elapsed))

    def offer_snooze(self, now: float) -> None:
        """Journal only buttons offered before the final attempt."""
        duration = self.options.snooze_duration
        if (
            duration
            and self.next_slot < self.options.max_attempts
            and now + duration < self.created_at + SESSION_TTL
        ):
            self.available_snoozes.add(self.next_slot)

    @property
    def next_due(self) -> float:
        """Return the next repeat or final expiry time in UTC seconds."""
        return (
            self.created_at
            + self.schedule_shift
            + self.next_slot * self.options.repeat_interval
        )

    @property
    def expires_at(self) -> float:
        """Bound a snoozed schedule by the lifetime of the action token."""
        return min(
            self.created_at + SESSION_TTL,
            self.created_at
            + self.schedule_shift
            + self.slot_limit * self.options.repeat_interval,
        )

    def attempt_ttl_ms(self, now: float) -> int:
        """Give a delayed attempt only the remainder of its scheduled window."""
        options = self.options
        interval = options.repeat_interval
        window = options.expires_after or interval
        if self.next_slot == self.slot_limit and not options.clear_on_expiry:
            # A retained final button remains usable after repeats end.
            window = options.expires_after or 3600
            until = self.created_at + SESSION_TTL
        else:
            until = min(
                self.created_at + self.schedule_shift + self.next_slot * interval,
                self.expires_at,
            )
        # The relay omits zero. One millisecond requests immediate delivery.
        return max(1, min(int(window * 1000), math.ceil((until - now) * 1000)))

    def snooze_action(self, slot: int) -> str:
        """Bind a snooze action to a specific attempt on one device."""
        return f"{SNOOZE_ACTION_PREFIX}{slot}_{self.action_token}"

    def snooze(self, now: float) -> None:
        """Rebase the remaining schedule from this tap."""
        duration = self.options.snooze_duration
        if not duration:
            return
        if self.next_slot == self.options.max_attempts:
            self.extra_reminder = True
        self.schedule_shift = (
            now
            + duration
            - self.created_at
            - self.next_slot * self.options.repeat_interval
        )
        self.snoozed = True
        self.rescheduled.set()

    @property
    def key(self) -> tuple[str, str]:
        """Return the replacement key for this session."""
        return (self.target.device_id, self.options.tag)


REMINDER_MESSAGE = "A snoozed alert needs attention."


@dataclass(frozen=True, slots=True)
class LateReminder:
    """Keep enough information for one reminder without resuming escalation."""

    duration: float
    slots: tuple[int, ...]
    channel: str
    interval: float
    window: float | None
    title: str = "Snoozed alert"
    message: str = REMINDER_MESSAGE
    label: str = "Acknowledge"

    @classmethod
    def from_session(cls, session: AcknowledgementSession) -> LateReminder | None:
        """Only preserve unspent buttons, never the escalation plan."""
        opts = session.options
        if (
            not opts.snooze_duration
            or not session.available_snoozes
            or session.extra_reminder
        ):
            return None
        return cls(
            opts.snooze_duration,
            tuple(sorted(session.available_snoozes)),
            opts.channel,
            opts.repeat_interval,
            opts.expires_after,
            opts.title,
            opts.message,
            opts.acknowledgement_label,
        )

    @classmethod
    def restore(cls, data: dict[str, Any], memory: bool) -> LateReminder | None:
        """Discard invalid reminder data without disabling acknowledgement."""
        try:
            duration = float(data["duration"])
            interval = float(data["interval"])
            slots = tuple(data["slots"])
            window = data.get("window")
            if not (
                MIN_ACK_REPEAT_INTERVAL <= duration <= MAX_ACK_REPEAT_INTERVAL
                and MIN_ACK_REPEAT_INTERVAL <= interval <= MAX_ACK_REPEAT_INTERVAL
                and (window is None or 1 <= window <= SESSION_TTL)
                and slots
                and all(type(n) is int and 1 <= n < MAX_ACK_ATTEMPTS for n in slots)
            ):
                return None
            fields = (
                {k: _string(data, k) for k in ("title", "message", "label")}
                if memory
                else {}
            )
            return cls(
                duration, slots, _string(data, "channel"), interval, window, **fields
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            return None


@dataclass(frozen=True, slots=True)
class StaleAcknowledgement:
    """Late action token without permission to repeat or clear at startup."""

    target: AndroidTarget
    session_id: str
    action_token: str
    tag: str
    attempts_sent: int
    created_at: float
    group: ResponseGroup | None = None
    restored: bool = True
    reminder: LateReminder | None = None
    origin: AlertOrigin | None = None

    def reminder_session(self) -> AcknowledgementSession | None:
        """Reopen only this phone for one final, non-escalating reminder."""
        info = self.reminder
        if not info or self.attempts_sent > MAX_ACK_ATTEMPTS:
            return None
        options = AcknowledgementOptions(
            title=info.title,
            message=info.message,
            tag=self.tag,
            channel=info.channel,
            acknowledgement_label=info.label,
            repeat_interval=info.interval,
            max_attempts=self.attempts_sent,
            snooze_duration=info.duration,
            expires_after=info.window,
            group=self.group,
            origin=self.origin,
        )
        return AcknowledgementSession(
            self.target,
            self.session_id,
            self.action_token,
            options,
            asyncio.Event(),
            attempts_sent=self.attempts_sent,
            created_at=self.created_at,
            next_slot=self.attempts_sent,
            available_snoozes=set(info.slots),
            already_expired=True,
        )

    @property
    def group_id(self) -> str | None:
        """Expose a batch ID even when each phone acknowledges independently."""
        if self.origin:
            return self.origin.group_id
        return self.group.group_id if self.group else None

    @property
    def key(self) -> tuple[str, str]:
        """Identify the tag owner on a single phone."""
        return (self.target.device_id, self.tag)

    @classmethod
    def from_session(cls, session: AcknowledgementSession) -> StaleAcknowledgement:
        """Drop private content and keep the last acknowledgement actionable."""
        return cls(
            session.target,
            session.session_id,
            session.action_token,
            session.options.tag,
            session.attempts_sent,
            session.created_at,
            session.options.group,
            restored=False,
            reminder=LateReminder.from_session(session),
            origin=session.options.origin,
        )


def target_to_dict(target: AndroidTarget) -> dict[str, Any]:
    """Serialize the stable routing fields needed for restart reconciliation."""
    return {
        "device_id": target.device_id,
        "device_name": target.device_name,
        "webhook_id": target.webhook_id,
        "notify_service": target.notify_service,
        "wear_os": target.wear_os,
    }


def target_from_dict(data: dict[str, Any]) -> AndroidTarget:
    """Validate a persisted Android target."""
    values = {key: data[key] for key in ("device_id", "device_name", "webhook_id")}
    if not all(isinstance(value, str) and value for value in values.values()):
        raise ValueError("Invalid persisted Android target")
    service = data["notify_service"]
    if service is not None and (
        not isinstance(service, str) or not service.startswith("mobile_app_")
    ):
        raise ValueError("Invalid persisted Mobile App service")
    return AndroidTarget(
        **values, notify_service=service, wear_os=data.get("wear_os") is True
    )


def prompt_to_dict(session: PromptSession) -> dict[str, Any]:
    """Store prompt metadata without storing questions or answers."""
    return {
        "session_id": session.session_id,
        "target": target_to_dict(session.target),
        "tag": session.tag,
        "actions_by_token": session.actions_by_token,
        "group_id": session.group.group_id if session.group else None,
        "text_input": session.text_input,
        "multiple": session.multiple,
        "sticky": session.sticky,
        "created_at": session.created_at,
    }


def confirmation_to_dict(session: ConfirmationSession) -> dict[str, Any]:
    """Keep enough information to route late receipts."""
    return {
        "session_id": session.session_id,
        "target": target_to_dict(session.target),
        "tag": session.tag,
        "created_at": session.created_at,
    }


def ack_to_dict(
    session: AcknowledgementSession, *, in_memory: bool = False
) -> dict[str, Any]:
    """Keep title and message only while resumption is explicitly enabled."""
    data = stale_ack_to_dict(StaleAcknowledgement.from_session(session))
    data["active"] = not session.already_expired or session.snoozed or in_memory
    options = session.options
    if options.resume_after_restart or in_memory or session.snoozed:
        data["resume"] = {
            "resume_after_restart": options.resume_after_restart,
            "title": options.title,
            "message": options.message,
            "channel": options.channel,
            "acknowledgement_label": options.acknowledgement_label,
            "repeat_interval": options.repeat_interval,
            "max_attempts": options.max_attempts,
            "clear_on_expiry": options.clear_on_expiry,
            "expires_after": options.expires_after,
            "escalation_channel": options.escalation_channel,
            "escalation_speech": options.escalation_speech,
            "next_slot": session.next_slot,
            "snooze_duration": options.snooze_duration,
            "snooze_label": options.snooze_label,
            "schedule_shift": session.schedule_shift,
            "snoozed": session.snoozed,
            "available_snoozes": sorted(session.available_snoozes),
            "extra_reminder": session.extra_reminder,
            "already_expired": session.already_expired,
            "backup_targets": [
                target_to_dict(target) for target in options.backup_targets
            ],
            "backup_after": options.backup_after,
            "backup_started": bool(options.group and options.group.backup_started),
        }
        if not (options.resume_after_restart or in_memory):
            # A tap promises a reminder. Keep private text and custom labels
            # out of storage unless message persistence was explicitly enabled.
            data["resume"].update(
                title="Snoozed alert",
                message=REMINDER_MESSAGE,
                acknowledgement_label="Acknowledge",
                snooze_label=None,
                escalation_speech=False,
            )
        if (
            options.backup_targets
            and options.group
            and (plan := options.group.backup_plan)
            and plan.pending
        ):
            data["resume"]["pending_backups"] = {
                "started_at": plan.started_at,
                "shift": plan.shift,
                "remaining": plan.remaining,
                "devices": sorted(plan.pending),
            }
    return data


def stale_ack_to_dict(
    stale: StaleAcknowledgement, *, in_memory: bool = False
) -> dict[str, Any]:
    """No cleanup is scheduled from a late-action record."""
    record: dict[str, Any] = {
        "target": target_to_dict(stale.target),
        "session_id": stale.session_id,
        "action_token": stale.action_token,
        "tag": stale.tag,
        "attempts_sent": stale.attempts_sent,
        "created_at": stale.created_at,
        "group_id": stale.group.group_id if stale.group else None,
        "origin": asdict(stale.origin) if stale.origin else None,
    }
    if stale.reminder:
        details = asdict(stale.reminder)
        if not in_memory:
            for field_name in ("title", "message", "label"):
                details.pop(field_name)
        record["reminder"] = details
    return record


def _string(item: dict[str, Any], key: str) -> str:
    value = item[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonempty string")
    return value


def _restore_backups(
    data: dict[str, Any], stale: StaleAcknowledgement, limit: int
) -> tuple[AndroidTarget, ...]:
    """Never start a second escalation from a backup or an ungrouped record."""
    targets = data.get("backup_targets")
    if not targets:
        return ()
    if (
        not isinstance(targets, list)
        or not stale.origin
        or stale.origin.backup
        or not stale.group
        or stale.group.group_id != stale.origin.group_id
        or not 1 <= int(data["backup_after"]) < limit
    ):
        raise ValueError("Invalid escalation settings")
    backups = tuple(target_from_dict(target) for target in targets)
    if len({item.device_id for item in (*backups, stale.target)}) != len(backups) + 1:
        raise ValueError("Duplicate escalation target")
    return backups


def _restore_backup_plan(
    data: dict[str, Any], targets: tuple[AndroidTarget, ...], limit: int, cutoff: float
) -> BackupPlan | None:
    """Restrict pending work to the previously selected registrations."""
    if not targets or not (saved := data.get("pending_backups")):
        return None
    start = float(saved["started_at"])
    shift = float(saved["shift"])
    remaining = int(saved["remaining"])
    devices = saved["devices"]
    if not (
        cutoff <= start <= cutoff + SESSION_TTL
        and 0 < shift < SESSION_TTL
        and 1 <= remaining <= limit - int(data["backup_after"])
        and isinstance(devices, list)
        and set(devices) <= {target.device_id for target in targets}
    ):
        raise ValueError("Invalid pending backups")
    return BackupPlan(start, shift, remaining, set(devices))


def _restore_escalation(
    data: dict[str, Any],
    stale: StaleAcknowledgement,
    backups: tuple[AndroidTarget, ...],
    limit: int,
    cutoff: float,
) -> None:
    """Reconnect the shared escalation without relaunching joined phones."""
    if stale.group and (plan := _restore_backup_plan(data, backups, limit, cutoff)):
        stale.group.backup_plan = plan
        stale.group.backup_started = True
    if stale.group and (
        data.get("backup_started") is True or (stale.origin and stale.origin.backup)
    ):
        stale.group.backup_started = True


def restore_acknowledgement(
    item: dict[str, Any],
    groups: dict[str, ResponseGroup],
    cutoff: float,
    *,
    in_memory: bool = False,
) -> AcknowledgementSession | StaleAcknowledgement:
    """Discard damaged or expired sessions before scheduling any work."""
    origin = item.get("origin")
    stale = StaleAcknowledgement(
        reminder=LateReminder.restore(item["reminder"], in_memory)
        if isinstance(item.get("reminder"), dict)
        else None,
        origin=AlertOrigin(
            group_id=_string(origin, "group_id"),
            selection=_string(origin, "selection"),
            generated_tag=origin.get("generated_tag") is True,
            backup=origin.get("backup") is True,
            immediate=origin.get("immediate") is True,
        )
        if isinstance(origin, dict)
        else None,
        target=target_from_dict(item["target"]),
        session_id=_string(item, "session_id"),
        action_token=_string(item, "action_token"),
        tag=_string(item, "tag"),
        attempts_sent=int(item["attempts_sent"]),
        created_at=float(item["created_at"]),
        group=restore_group(item, groups),
    )
    if (
        not math.isfinite(stale.created_at)
        or stale.created_at < cutoff
        or not 1 <= stale.attempts_sent <= MAX_ACK_ATTEMPTS + 1
        or not stale.action_token.startswith(ACK_NOTIFICATION_ACTION_PREFIX)
    ):
        raise ValueError("Invalid acknowledgement metadata")
    if item.get("active") is not True or not isinstance(item.get("resume"), dict):
        return stale
    data = item["resume"]
    # Older builds accepted command text. Keep the late button and report
    # a restart interruption, but never replay the command as an alert.
    message = _string(data, "message")
    if message.strip() in RESERVED_NOTIFICATION_MESSAGES:
        return stale
    interval = float(data["repeat_interval"])
    limit = int(data["max_attempts"])
    slot = int(data["next_slot"])
    extra = data.get("extra_reminder") is True
    available = data.get(
        "available_snoozes", [slot] if slot < limit and not data.get("snoozed") else []
    )
    if not isinstance(available, list) or any(
        type(n) is not int or not 1 <= n <= slot or n >= limit for n in available
    ):
        raise ValueError("Invalid snooze buttons")
    duration = data.get("snooze_duration")
    window = data.get("expires_after")
    if window is not None:
        window = float(window)
        if not 1 <= window <= SESSION_TTL:
            raise ValueError("Invalid offline delivery window")
    shift = float(data.get("schedule_shift", 0))
    if duration is not None:
        duration = float(duration)
        if not MIN_ACK_REPEAT_INTERVAL <= duration <= MAX_ACK_REPEAT_INTERVAL:
            raise ValueError("Invalid snooze duration")
    if not (
        MIN_ACK_REPEAT_INTERVAL <= interval <= MAX_ACK_REPEAT_INTERVAL
        and stale.attempts_sent <= slot <= limit + int(extra)
        and limit <= MAX_ACK_ATTEMPTS
        and (not extra or (duration and slot >= limit))
        # After a snooze the next slot can fall beyond the token lifetime.
        # The previous slot must still be valid. expires_at caps the wait.
        and 0 <= slot * interval + shift < SESSION_TTL + interval
        and (duration or not data.get("snoozed"))
        and (
            duration
            or not shift
            or (stale.origin and stale.origin.backup and shift > 0)
        )
    ):
        raise ValueError("Invalid saved alert schedule")
    backups = _restore_backups(data, stale, limit)
    options = AcknowledgementOptions(
        title=_string(data, "title"),
        backup_targets=backups,
        backup_after=int(data["backup_after"]) if backups else 0,
        message=message,
        tag=stale.tag,
        channel=_string(data, "channel"),
        acknowledgement_label=_string(data, "acknowledgement_label"),
        repeat_interval=interval,
        snooze_duration=duration,
        snooze_label=_string(data, "snooze_label")
        if data.get("snooze_label")
        else None,
        max_attempts=limit,
        resume_after_restart=data.get("resume_after_restart", True) is True,
        clear_on_expiry=data.get("clear_on_expiry") is True,
        expires_after=window,
        escalation_channel=_string(data, "escalation_channel")
        if data.get("escalation_channel")
        else None,
        escalation_speech=data.get("escalation_speech") is True,
        group=stale.group,
        origin=stale.origin,
    )
    _restore_escalation(data, stale, backups, limit, cutoff)
    return AcknowledgementSession(
        target=stale.target,
        session_id=stale.session_id,
        action_token=stale.action_token,
        options=options,
        stop_event=asyncio.Event(),
        attempts_sent=stale.attempts_sent,
        created_at=stale.created_at,
        next_slot=slot,
        extra_reminder=extra,
        already_expired=extra and data.get("already_expired") is True,
        available_snoozes=set(available),
        snoozed=data.get("snoozed") is True,
        schedule_shift=shift,
    )
