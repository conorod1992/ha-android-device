"""Friendly notifications and bounded acknowledgement sessions."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from math import ceil
from typing import Any
from uuid import uuid4

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .commands import IMMEDIATE_DELIVERY, payload, tts_payload
from .const import (
    ACK_NOTIFICATION_ACTION_PREFIX,
    DATA_CONFIG_ENTRY,
    DATA_NOTIFICATION_MANAGER,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    EVENT_MOBILE_APP_NOTIFICATION_RECEIVED,
    EVENT_NOTIFICATION_ACKNOWLEDGED,
    EVENT_NOTIFICATION_ACTION,
    EVENT_NOTIFICATION_ENDED,
    EVENT_NOTIFICATION_EXPIRED,
    EVENT_NOTIFICATION_RECEIVED,
    EVENT_NOTIFICATION_SNOOZED,
    NOTIFICATION_ACTION_PREFIX,
    SESSION_TTL,
    SIGNAL_ALERT_COUNT,
    SNOOZE_ACTION_PREFIX,
)
from .device import AndroidTarget
from .notification_payloads import CLEAR_DELIVERY, receipt_fields, receipt_id
from .runtime import (
    DISPATCH_CONTEXT,
    SessionLocks,
    async_create_background_task,
    ensure_running,
    with_event_context,
)
from .sessions import (
    AcknowledgementOptions,
    AcknowledgementSession,
    BackupPlan,
    ConfirmationSession,
    PromptSession,
    ResponseGroup,
    StaleAcknowledgement,
    ack_to_dict,
    confirmation_to_dict,
    prompt_to_dict,
    restore_acknowledgement,
    restore_group,
    stale_ack_to_dict,
    target_from_dict,
)

_LOGGER = logging.getLogger(__name__)

SendNotification = Callable[[AndroidTarget, dict[str, Any]], Awaitable[None]]
MAX_PROMPT_SESSIONS = 100
MAX_CONFIRMATION_SESSIONS = 100
MAX_PERSISTED_ACKNOWLEDGEMENTS = 100
STORE_VERSION = 1
STORE_KEY = f"{DOMAIN}.notification_sessions"
REPLY_CLEAR_DELAY = 0.75
MAX_RESTORE_DELAY = 300


class _SessionLoadError(HomeAssistantError):
    """The existing store must remain untouched until it can be read."""


def _new_alert_session(
    target: AndroidTarget,
    options: AcknowledgementOptions,
    started_at: float | None,
    schedule_shift: float,
) -> AcknowledgementSession:
    """Start a new schedule or join the remaining slots on an existing one."""
    session = AcknowledgementSession(
        target=target,
        session_id=uuid4().hex,
        action_token=f"{ACK_NOTIFICATION_ACTION_PREFIX}{uuid4().hex}",
        options=options,
        stop_event=asyncio.Event(),
        created_at=time.time() if started_at is None else started_at,
        schedule_shift=schedule_shift,
    )
    if started_at is not None:
        # A backup can wait behind another operation on the same tag.
        # Skip any slots missed while waiting and keep the original limit.
        now = time.time()
        if now >= session.expires_at:
            raise HomeAssistantError("Backup alert has expired")
        elapsed = (now - started_at - schedule_shift) / options.repeat_interval
        session.next_slot = max(1, int(elapsed) + 1)
    session.offer_snooze(time.time())
    return session


def _action_payloads(
    tokens: dict[str, str],
    actions: list[dict[str, str]],
    *,
    require_unlock: bool,
    text_input: bool,
) -> list[dict[str, Any]]:
    action_payloads = []
    for token, item in zip(tokens, actions, strict=True):
        action_data: dict[str, Any] = {"action": token, "title": item["title"]}
        if require_unlock:
            action_data["authenticationRequired"] = True
        if text_input:
            action_data["behavior"] = "textInput"
        action_payloads.append(action_data)
    return action_payloads


def _record_dispatch(
    group: ResponseGroup | None,
    target: AndroidTarget,
    error: BaseException | None = None,
) -> None:
    if group:
        delivery = group.deliveries[target.device_id]
        delivery["dispatched"] = error is None
        if error is not None:
            delivery.update(received=None, error=str(error) or "Cancelled")


class PrimaryDispatchError(HomeAssistantError):
    """Preserve the failed attempt and its prior owner until sibling sends settle."""

    def __init__(
        self,
        session: AcknowledgementSession,
        reason: Exception,
        previous: AcknowledgementSession | None,
    ) -> None:
        """Keep the original schedule for bounded retries."""
        super().__init__(str(reason))
        self.session = session
        self.previous = previous


class NotificationManager:
    """Own one Companion action listener and all friendly notification state."""

    def __init__(
        self,
        hass: HomeAssistant,
        send: SendNotification,
        store: Store[dict[str, Any]] | None = None,
    ) -> None:
        """Initialize bounded runtime and persisted action state."""
        self.hass = hass
        self._send = send
        self._store = (
            store
            if store is not None
            else (
                Store(hass, STORE_VERSION, STORE_KEY)
                if hasattr(hass, "config")
                else None
            )
        )
        self._loaded = self._store is None
        self._last_count: int | None = None
        self._save_failed = False
        self.reload_alerts: list[dict[str, Any]] | None = None
        self._load_lock = asyncio.Lock()
        self.prompts: OrderedDict[str, PromptSession] = OrderedDict()
        self.confirmations: OrderedDict[str, ConfirmationSession] = OrderedDict()
        self.acknowledgements: dict[tuple[str, str], AcknowledgementSession] = {}
        self._pending_acknowledgements: dict[str, AcknowledgementSession] = {}
        self.stale_acknowledgements: dict[str, StaleAcknowledgement] = {}
        self._ack_locks = SessionLocks()
        self._waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._requests: set[asyncio.Task[None]] = set()
        self._startup = asyncio.Event()
        if not isinstance(hass, HomeAssistant):
            self._startup.set()
        self._interrupted: list[StaleAcknowledgement] = []
        self._closing = False
        self._unsubscribers: list[Callable[[], None]] = []
        self._restore_task: asyncio.Task[None] | None = None

    def _background(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = async_create_background_task(
            self.hass, coro, f"{DOMAIN} notification request"
        )
        self._requests.add(task)
        task.add_done_callback(self._requests.discard)
        return task

    async def async_wait_for_response(
        self, key: str, send: Callable[[], Awaitable[Any]], wait_seconds: float
    ) -> dict[str, Any]:
        """Return the first response without waiting for slow sibling sends."""
        ensure_running(self._closing)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        response: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._waiters[key] = response

        async def dispatch() -> None:
            # Let an in-flight send finish so it can clear a losing prompt.
            # The original deadline also bounds work after a fast reply.
            try:
                async with asyncio.timeout_at(deadline):
                    await send()
            except TimeoutError:
                self._resolve_waiter(key, {"status": "timeout"})
            except asyncio.CancelledError:
                self._resolve_waiter(key, {"status": "cancelled"})
                raise
            except Exception as err:  # noqa: BLE001 - forward dispatch errors to the script
                if not response.done():
                    response.set_exception(err)

        task = self._background(dispatch())
        try:
            async with asyncio.timeout_at(deadline):
                return await asyncio.shield(response)
        except TimeoutError:
            return response.result() if response.done() else {"status": "timeout"}
        finally:
            self._waiters.pop(key, None)
            if not response.done():
                response.cancel()
                task.cancel()

    def cancel_question(self, group: ResponseGroup) -> None:
        """Invalidate replies before scheduling best-effort network cleanup."""
        for session_id, item in tuple(self.confirmations.items()):
            if item.question is group:
                self.confirmations.pop(session_id, None)
        if group.claim("cancelled") and not self._closing:
            self._background(self.async_end_question(group))

    def _resolve_waiter(self, key: str, result: dict[str, Any]) -> None:
        future = self._waiters.get(key)
        if future and not future.done():
            future.set_result(result)

    def async_register(self) -> None:
        """Register shared listeners once."""
        if self._unsubscribers:
            return
        self._unsubscribers.append(
            self.hass.bus.async_listen(
                EVENT_MOBILE_APP_NOTIFICATION_ACTION,
                with_event_context(self._async_handle_action),
            )
        )
        self._unsubscribers.append(
            self.hass.bus.async_listen(
                EVENT_MOBILE_APP_NOTIFICATION_RECEIVED,
                with_event_context(self._async_handle_received),
            )
        )
        self._unsubscribers.append(
            self.hass.bus.async_listen(
                EVENT_HOMEASSISTANT_STOP,
                self._async_handle_hass_stop,
            )
        )
        if isinstance(self.hass, HomeAssistant):
            self._unsubscribers.append(async_at_started(self.hass, self._async_started))
        if self._store is not None:
            self._restore_task = async_create_background_task(
                self.hass,
                self._async_restore_sessions(),
                f"{DOMAIN} restore notification sessions",
            )

    @callback
    def _async_started(self, _hass: HomeAssistant) -> None:
        """Wait for Mobile App and automation listeners before replaying work."""
        self._startup.set()
        for stale in self._interrupted:
            if stale.action_token in self.stale_acknowledgements:
                self._fire_expired(stale, "restart")
        self._interrupted.clear()

    async def _async_restore_sessions(self) -> None:
        """Retry startup reads without blocking HA or waiting for another action."""
        delay = 1
        while not self._closing:
            try:
                await self._async_ensure_loaded()
            except _SessionLoadError:
                if delay == 1:
                    _LOGGER.warning(
                        "Cannot read notification sessions. Retrying in background",
                        exc_info=True,
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 2, MAX_RESTORE_DELAY)
            else:
                return

    async def _async_ensure_loaded(self) -> None:
        """Restore bounded metadata once and reconcile managed notifications."""
        ensure_running(self._closing)
        if self._loaded:
            return
        async with self._load_lock:
            ensure_running(self._closing)
            if self._loaded:
                return
            try:
                raw = (
                    await self._store.async_load() if self._store is not None else None
                )
            except Exception as err:
                # A failed read is not an empty store. Leave _loaded false so
                # saves stay disabled and the next caller retries under the lock.
                raise _SessionLoadError(
                    "Cannot read notification sessions. Try again later."
                ) from err
            ensure_running(self._closing)
            if self.reload_alerts is not None:
                raw = {
                    **(raw if isinstance(raw, dict) else {}),
                    "acknowledgements": self.reload_alerts,
                }
            if isinstance(raw, dict):
                self._restore(raw)
            self.reload_alerts = None
            self._loaded = True
            for session in list(self.acknowledgements.values()):
                self._schedule_alert(session, resumed=True)
            await self._async_save()
            if self._startup.is_set():
                self._async_started(self.hass)

    def _restore(self, raw: dict[str, Any]) -> None:
        """Validate and restore only minimal, unexpired session metadata."""
        cutoff = time.time() - SESSION_TTL
        groups: dict[str, ResponseGroup] = {}
        self._restore_confirmations(raw, cutoff)
        alerts = raw.get("acknowledgements")
        if isinstance(alerts, list):
            self._restore_alerts(
                alerts[-MAX_PERSISTED_ACKNOWLEDGEMENTS:], groups, cutoff
            )
        # The dispatch journal contains only sends that acquired their tag.
        # Treat these as potentially delivered, without replaying the send.
        self._restore_prompts(raw.get("prompts"), groups, cutoff)
        for key in self.acknowledgements:
            self._retire_prompts(key)
        for late in self.stale_acknowledgements.values():
            self._retire_prompts(late.key)
        self._restore_prompts(raw.get("pending_prompts"), groups, cutoff, pending=True)

    def _restore_prompts(
        self,
        items: Any,
        groups: dict[str, ResponseGroup],
        cutoff: float,
        *,
        pending: bool = False,
    ) -> None:
        if not isinstance(items, list):
            return
        for item in items[-MAX_PROMPT_SESSIONS:]:
            try:
                session = PromptSession(
                    session_id=item["session_id"],
                    target=target_from_dict(item["target"]),
                    tag=item.get("tag"),
                    actions_by_token=dict(item["actions_by_token"]),
                    group=restore_group(item, groups),
                    text_input=item.get("text_input") is True,
                    multiple=item.get("multiple") is True,
                    sticky=item.get("sticky") is True,
                    created_at=float(item["created_at"]),
                )
                if (
                    session.created_at >= cutoff
                    and session.session_id
                    and isinstance(session.session_id, str)
                    and (session.tag is None or isinstance(session.tag, str))
                    and session.actions_by_token
                    and all(
                        isinstance(token, str)
                        and token.startswith(NOTIFICATION_ACTION_PREFIX)
                        and isinstance(action_id, str)
                        for token, action_id in session.actions_by_token.items()
                    )
                ):
                    if pending and session.display_tag:
                        key = (session.target.device_id, session.display_tag)
                        self._retire_prompts(key)
                        self._forget_late_actions(key)
                        self.acknowledgements.pop(key, None)
                    self.prompts[session.session_id] = session
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                continue
        while len(self.prompts) > MAX_PROMPT_SESSIONS:
            self.prompts.popitem(last=False)

    def _restore_alerts(
        self, items: list[Any], groups: dict[str, ResponseGroup], cutoff: float
    ) -> None:
        """Never clear retained tags during startup or replay a backlog."""
        seen = set()
        for item in reversed(items):
            try:
                record = restore_acknowledgement(
                    item, groups, cutoff, in_memory=self.reload_alerts is not None
                )
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                continue
            if record.key in seen or record.created_at > time.time():
                continue
            seen.add(record.key)
            if isinstance(record, AcknowledgementSession):
                self.acknowledgements[record.key] = record
            else:
                self.stale_acknowledgements[record.action_token] = record
                if item.get("active") is True:
                    self._interrupted.append(record)

    def _restore_confirmations(self, raw: dict[str, Any], cutoff: float) -> None:
        """Restore only valid, unexpired canonical target correlations."""
        confirmation_items = raw.get("confirmations", [])
        for item in confirmation_items if isinstance(confirmation_items, list) else []:
            try:
                session = ConfirmationSession(
                    session_id=item["session_id"],
                    target=target_from_dict(item["target"]),
                    tag=item.get("tag"),
                    created_at=float(item["created_at"]),
                )
                if (
                    session.created_at >= cutoff
                    and isinstance(session.session_id, str)
                    and session.session_id
                    and (session.tag is None or isinstance(session.tag, str))
                ):
                    self.confirmations[session.session_id] = session
            except (KeyError, TypeError, ValueError):
                continue
        while len(self.confirmations) > MAX_CONFIRMATION_SESSIONS:
            self.confirmations.popitem(last=False)

    def _schedule_alert(
        self, session: AcknowledgementSession, *, resumed: bool = False
    ) -> None:
        session.task = async_create_background_task(
            self.hass,
            self._async_repeat_acknowledgement(session, resumed=resumed),
            f"{DOMAIN} acknowledgement {session.target.device_id}",
        )

    def _saved_alerts(self, *, in_memory: bool = False) -> list[dict[str, Any]]:
        # Prefer active alerts over late tokens if the storage bound is reached.
        records = [
            stale_ack_to_dict(item, in_memory=in_memory)
            for item in self.stale_acknowledgements.values()
            if not (item.group and item.group.winner)
        ]
        # A first dispatch owns its slot in the on-disk snapshot. The old
        # owner stays live in memory until success, so a failed replacement
        # can roll back without losing its button or repeat schedule.
        owners = self.acknowledgements.copy()
        owners.update(
            (session.key, session)
            for session in self._pending_acknowledgements.values()
            if not (session.options.group and session.options.group.winner)
        )
        for session in owners.values():
            if session.options.group and session.options.group.winner:
                continue
            record = ack_to_dict(session, in_memory=in_memory)
            record["attempts_sent"] = max(1, session.attempts_sent)
            records.append(record)
        return records[-MAX_PERSISTED_ACKNOWLEDGEMENTS:]

    @property
    def alert_count(self) -> int | None:
        """Count outstanding phone alerts, including unexpired late buttons."""
        if not self._loaded:
            return None
        cutoff = time.time() - SESSION_TTL
        return sum(
            1
            for session in self.acknowledgements.values()
            if not (session.options.group and session.options.group.winner)
        ) + sum(
            1
            for late in self.stale_acknowledgements.values()
            if late.created_at >= cutoff and not (late.group and late.group.winner)
        )

    def diagnostics(self) -> dict[str, Any]:
        """Report counts and storage health without exposing session metadata."""
        return {
            "store_loaded": self._loaded,
            "last_save_failed": self._save_failed,
            "prompts": len(self.prompts),
            "pending_receipts": len(self.confirmations),
            "active_alerts": len(self.acknowledgements),
            "retained_buttons": len(self.stale_acknowledgements),
            "snoozed": sum(item.snoozed for item in self.acknowledgements.values()),
            "pending_alert_sends": len(self._pending_acknowledgements),
        }

    async def _async_save(self) -> None:
        """Persist the bounded metadata needed to recognize existing actions."""
        self._prune_expired()
        if self._closing or self._store is None or not self._loaded:
            return
        count = self.alert_count
        if self._last_count != count:
            self._last_count = count
            if isinstance(self.hass, HomeAssistant):
                async_dispatcher_send(self.hass, SIGNAL_ALERT_COUNT, count)
        pending = [
            prompt_to_dict(item)
            for item in self.prompts.values()
            if item.pending and item.dispatching and item.persist
        ]
        try:
            await self._store.async_save(
                {
                    **({"pending_prompts": pending} if pending else {}),
                    "prompts": [
                        prompt_to_dict(item)
                        for item in self.prompts.values()
                        if not item.pending and item.persist
                    ],
                    "confirmations": [
                        confirmation_to_dict(item)
                        for item in self.confirmations.values()
                        if item.session_id not in self._waiters
                        and item.question is None
                    ],
                    "acknowledgements": self._saved_alerts(),
                }
            )
        except Exception:  # noqa: BLE001 - preserve live controls if persistence fails
            self._save_failed = True
            _LOGGER.warning(
                "Could not save notification session metadata", exc_info=True
            )
        else:
            self._save_failed = False

    async def async_prompt(  # noqa: PLR0913 - explicit public prompt options
        self,
        target: AndroidTarget,
        *,
        title: str,
        message: str,
        tag: str | None,
        actions: list[dict[str, str]],
        require_unlock: bool = False,
        show_in_android_auto: bool = False,
        confirm_delivery: bool = False,
        text_input: bool = False,
        presentation: dict[str, Any] | None = None,
        group: ResponseGroup | None = None,
        multiple: bool = False,
    ) -> PromptSession:
        """Send one isolated actionable notification."""
        await self._async_ensure_loaded()
        ensure_running(self._closing)
        session_id = uuid4().hex
        actions_by_token = {
            f"{NOTIFICATION_ACTION_PREFIX}{uuid4().hex}": item["id"] for item in actions
        }
        session = PromptSession(
            session_id,
            target,
            tag,
            actions_by_token,
            time.time(),
            group=group,
            text_input=text_input,
            multiple=multiple,
            sticky=bool(presentation and presentation.get("sticky")),
            pending=True,
        )
        if group and group.winner:
            raise HomeAssistantError("Question already answered")
        self.prompts[session_id] = session
        while len(self.prompts) > MAX_PROMPT_SESSIONS:
            self.prompts.popitem(last=False)
        notification_data: dict[str, Any] = {
            **(presentation or {}),
            "actions": _action_payloads(
                actions_by_token,
                actions,
                require_unlock=require_unlock,
                text_input=text_input,
            ),
        }
        if session.display_tag:
            notification_data["tag"] = session.display_tag
        if show_in_android_auto:
            notification_data["car_ui"] = True
        try:
            waiting = group if group and group.transient else None
            if waiting:
                waiting.deliveries[target.device_id] = {
                    "device_id": target.device_id,
                    "device_name": target.device_name,
                    "session_id": session_id,
                    "dispatched": None,
                    "received": False if confirm_delivery else None,
                    "latency_ms": None,
                }
            if confirm_delivery:
                notification_data.update(receipt_fields(session_id))
                self._add_confirmation(session_id, target, tag, question=waiting)
            ensure_running(self._closing)
            await self.async_send_notification(
                target,
                {"title": title, "message": message, "data": notification_data},
                prompt=session,
            )
            _record_dispatch(waiting, target)
            session.pending = False
            if session.closed:
                await self._async_close_prompt(session)
            ensure_running(self._closing)
        except (Exception, asyncio.CancelledError) as err:
            _record_dispatch(waiting, target, err)
            self.prompts.pop(session_id, None)
            self.confirmations.pop(session_id, None)
            await self._async_save()
            raise
        await self._async_save()
        return session

    async def async_deliver_display(
        self, target: AndroidTarget, body: dict[str, Any], *, urgent: bool
    ) -> dict[str, Any]:
        """Do not let unavailable session storage suppress a one-off urgent alert."""
        data = body.get("data", {})
        try:
            if data.get("confirmation"):
                session = await self.async_send_confirmed(target, body, data.get("tag"))
                return {"session_id": session.session_id}
            await self.async_send_notification(target, body)
        except _SessionLoadError:
            if not urgent:
                raise
            ensure_running(self._closing)
            # Never guess who owns an existing tag. A resumed alert or its
            # cleanup must not overwrite the emergency fallback notification.
            isolated = dict(data)
            isolated.pop("confirmation", None)
            if "tag" in isolated:
                isolated["tag"] = f"adc_urgent_{uuid4().hex}"
            _LOGGER.warning(
                "Session storage unavailable. Sending urgent notification "
                "independently without replacement or receipt tracking"
            )
            await self._send(target, {**body, "data": isolated})
            return {"session_tracking": False, "tag": isolated.get("tag")}
        return {}

    async def async_send_notification(
        self,
        target: AndroidTarget,
        body: dict[str, Any],
        *,
        prompt: PromptSession | None = None,
    ) -> None:
        """Serialize tag replacements with acknowledgement and expiry cleanup."""
        ensure_running(self._closing)
        tag = body.get("data", {}).get("tag")
        if not tag:
            await self._async_dispatch_prompt_or_display(target, body, prompt)
            return
        await self._async_ensure_loaded()
        key = (target.device_id, tag)
        async with self._ack_locks.get(key):
            ensure_running(self._closing)
            await self._async_dispatch_prompt_or_display(target, body, prompt)
            ensure_running(self._closing)
            reason = (
                "stopped" if body["message"] == "clear_notification" else "replaced"
            )
            changed = self._forget_late_actions(key, reason)
            if self._retire_prompts(key) or changed:
                await self._async_save()
            # A deliberately reused tag must not be overwritten on the next repeat.
            if alert := self.acknowledgements.get(key):
                await self._async_stop_acknowledgement_locked(
                    alert, clear=False, reason=reason
                )

    async def _async_dispatch_prompt_or_display(
        self, target: AndroidTarget, body: dict[str, Any], prompt: PromptSession | None
    ) -> None:
        """Save actionable tokens before Companion can display their buttons."""
        if prompt:
            if prompt.persist:
                prompt.dispatching = True
                await self._async_save()
            ensure_running(self._closing)
            if prompt.closed or (prompt.group and prompt.group.winner):
                raise HomeAssistantError("Question already closed")
            if prompt.group and prompt.group.deadline is not None:
                remaining = prompt.group.deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise HomeAssistantError("Question timed out before dispatch")
                body["data"].update(
                    priority="high",
                    ttl=max(1, int(remaining * 1000)),
                    timeout=ceil(remaining),
                )
        await self._send(target, body)

    def _retire_prompts(self, key: tuple[str, str]) -> bool:
        changed = False
        for item in tuple(self.prompts.values()):
            if not item.pending and (item.target.device_id, item.display_tag) == key:
                self.prompts.pop(item.session_id, None)
                changed = True
        return changed

    async def async_send_confirmed(
        self,
        target: AndroidTarget,
        notify_payload: dict[str, Any],
        tag: str | None,
        *,
        session_id: str | None = None,
    ) -> ConfirmationSession:
        """Send with unique, persisted correlation for one canonical target."""
        await self._async_ensure_loaded()
        ensure_running(self._closing)
        session_id = session_id or uuid4().hex
        session = self._add_confirmation(session_id, target, tag)
        correlated_payload = dict(notify_payload)
        notification_data = dict(correlated_payload.get("data", {}))
        notification_data.update(receipt_fields(session_id))
        correlated_payload["data"] = notification_data
        try:
            await self._async_save()
            ensure_running(self._closing)
            await self.async_send_notification(target, correlated_payload)
            ensure_running(self._closing)
        except (Exception, asyncio.CancelledError):
            self.confirmations.pop(session_id, None)
            await self._async_save()
            raise
        return session

    def _add_confirmation(
        self,
        session_id: str,
        target: AndroidTarget,
        tag: str | None,
        *,
        question: ResponseGroup | None = None,
    ) -> ConfirmationSession:
        """Add one bounded canonical-target correlation."""
        session = ConfirmationSession(
            session_id, target, tag, time.time(), question, time.monotonic()
        )
        self.confirmations[session_id] = session
        while len(self.confirmations) > MAX_CONFIRMATION_SESSIONS:
            self.confirmations.popitem(last=False)
        return session

    def _backup_conflict(
        self,
        key: tuple[str, str],
        options: AcknowledgementOptions,
        started_at: float | None,
    ) -> bool:
        """Protect unrelated owners when a delayed or immediate backup joins."""
        origin = options.origin
        if prior := self.acknowledgements.get(key):
            return not (
                origin
                and origin.immediate
                and origin.replaces_fallback(prior.options.origin)
            )
        if any(
            (item.target.device_id, item.display_tag) == key
            for item in self.prompts.values()
        ):
            return True
        return any(
            item.key == key
            and not (
                origin
                and not origin.generated_tag
                and item.origin
                and item.origin.backup
                and not item.origin.generated_tag
                and item.origin.selection == origin.selection
                and item.origin.group_id != origin.group_id
                and started_at is not None
                and item.created_at <= started_at
            )
            for item in self.stale_acknowledgements.values()
        )

    def _has_active_primary(self, group: ResponseGroup | None) -> bool:
        """Only a live primary can bring a new backup into an alert."""
        return any(
            item.options.group is group
            and item.options.origin
            and not item.options.origin.backup
            and not item.stop_requests
            for item in self.acknowledgements.values()
        )

    def _ensure_alert_open(
        self, options: AcknowledgementOptions, started_at: float | None
    ) -> None:
        ensure_running(self._closing)
        if options.group and options.group.winner:
            raise HomeAssistantError("Alert already acknowledged")
        if (
            options.origin
            and options.origin.backup
            and started_at is not None
            and not self._has_active_primary(options.group)
        ):
            raise HomeAssistantError("Original alert is no longer active")

    async def _send_initial_alert(self, session: AcknowledgementSession) -> None:
        """Retry failed backups without retiring another owner."""
        try:
            await self._send_acknowledgement_attempt(session)
        except Exception as err:
            options = session.options
            if (
                options.origin
                and not options.origin.backup
                and not session.target.wear_os
                and session.next_slot < options.max_attempts
            ):
                raise PrimaryDispatchError(
                    session, err, self.acknowledgements.get(session.key)
                ) from err
            if (
                not options.origin
                or not options.origin.backup
                or session.key in self.acknowledgements
                or session.next_slot >= options.max_attempts
                or any(
                    item.key == session.key
                    for item in self.stale_acknowledgements.values()
                )
            ):
                raise
            session.initial_error = str(err)
            _LOGGER.warning(
                "Could not dispatch a backup alert to %s. Retrying at the next slot",
                session.target.device_name,
            )

    def _retain_uncertain_send(self, session: AcknowledgementSession) -> None:
        """Accept a possible tap without repeating a cancelled script's message."""
        key = session.key
        # Cancellation gives no delivery result. Never supersede a confirmed
        # owner or recreate a group already answered while sending.
        if (
            key in self.acknowledgements
            or (session.options.group and session.options.group.winner)
            or any(item.key == key for item in self.stale_acknowledgements.values())
            or any(
                (p.target.device_id, p.display_tag) == key
                for p in self.prompts.values()
            )
        ):
            return
        session.attempts_sent = 1
        self._retain_button(StaleAcknowledgement.from_session(session))

    async def _dispatch_pending(
        self, session: AcknowledgementSession, started_at: float | None
    ) -> None:
        """Keep uncertain deliveries in the reload journal until locks drain."""
        sending = False
        try:
            await self._async_save()
            self._ensure_alert_open(session.options, started_at)
            sending = True
            await self._send_initial_alert(session)
        except (Exception, asyncio.CancelledError) as err:
            if sending and isinstance(err, asyncio.CancelledError):
                if self._closing:
                    # The pending journal is part of the reload snapshot.
                    raise
                self._retain_uncertain_send(session)
            self._pending_acknowledgements.pop(session.action_token, None)
            await self._async_save()
            raise
        # A send that finished during unload already owns the phone's
        # button. Keep it in the journal until the handover drains it.
        ensure_running(self._closing)
        self._pending_acknowledgements.pop(session.action_token, None)

    async def async_start_acknowledgement(
        self,
        target: AndroidTarget,
        options: AcknowledgementOptions,
        *,
        started_at: float | None = None,
        schedule_shift: float = 0,
    ) -> AcknowledgementSession:
        """Dispatch a replacement before retiring the prior working session."""
        await self._async_ensure_loaded()
        key = (target.device_id, options.tag)
        old: AcknowledgementSession | None = None
        async with self._ack_locks.get(key):
            self._ensure_alert_open(options, started_at)
            old = self.acknowledgements.get(key)
            if (
                options.origin
                and options.origin.backup
                and self._backup_conflict(
                    key, options, started_at if started_at is not None else time.time()
                )
            ):
                raise HomeAssistantError(
                    "Backup tag already belongs to another notification"
                )
            # Other tags can be awaiting their first dispatch. Reserve their
            # slots too, counting replacements of active tags only once.
            if old is None:
                occupied = self.acknowledgements.keys() | {
                    pending.key for pending in self._pending_acknowledgements.values()
                }
                if len(occupied) >= MAX_PERSISTED_ACKNOWLEDGEMENTS:
                    raise HomeAssistantError(
                        f"Limit of {MAX_PERSISTED_ACKNOWLEDGEMENTS} active alerts "
                        "reached. Stop an existing alert before starting another."
                    )
            session = _new_alert_session(target, options, started_at, schedule_shift)
            # An action may arrive while notify is still returning. Let that
            # handler find this token and wait for ownership under the key lock,
            # without retiring the old working session until dispatch succeeds.
            self._pending_acknowledgements[session.action_token] = session
            # Transfer this device from the queued plan to the send journal
            # in one snapshot. A restart must never dispatch both.
            if started_at is not None and options.group and options.group.backup_plan:
                options.group.backup_plan.pending.discard(target.device_id)
            await self._dispatch_pending(session, started_at)
            session.attempts_sent = 1
            if old is not None:
                old.stop_event.set()
                if old.task is not None:
                    old.task.cancel()
            # Commit the dispatched token before yielding to task retirement
            # or storage. Caller cancellation must not leave the old,
            # stopped session owning the replacement's notification.
            self._forget_late_actions(key, "replaced")
            self._retire_prompts(key)
            self.acknowledgements[key] = session
            self._report_replacement(old, session)
            if options.group and options.group.winner:
                await self._async_stop_acknowledgement_locked(session, clear=True)
            else:
                self._schedule_alert(session)
                await self._async_save()
            if old is not None and old.task is not None:
                await asyncio.gather(old.task, return_exceptions=True)
        return session

    def _retry_has_live_peer(
        self, session: AcknowledgementSession, *, require_success: bool
    ) -> bool:
        """Match this invocation even when each phone answers independently."""
        origin = session.options.origin
        return bool(
            origin
            and any(
                owner.options.origin
                and owner.options.origin.group_id == origin.group_id
                and not owner.stop_requests
                and (not require_success or owner.initial_error is None)
                for owner in self.acknowledgements.values()
            )
        )

    async def async_retry_primary(self, failure: PrimaryDispatchError) -> bool:
        """Rejoin a live alert at the next original slot, without a second send."""
        session = failure.session
        group = session.options.group
        async with self._ack_locks.get(session.key):
            if (
                self._closing
                or (group and group.winner)
                or not self._retry_has_live_peer(
                    session, require_success=failure.previous is not None
                )
                or not self._retry_slot_available(failure)
            ):
                return False
            old = self.acknowledgements.get(session.key)
            if old:
                old.stop_event.set()
                if old.task:
                    old.task.cancel()
            session.attempts_sent = 1
            session.initial_error = str(failure)
            session.available_snoozes.clear()
            if group and group.backup_started:
                session.options = replace(
                    session.options, backup_targets=(), backup_after=0
                )
            self._forget_late_actions(session.key, "replaced")
            self.acknowledgements[session.key] = session
            self._report_replacement(old, session)
            self._schedule_alert(session)
            await self._async_save()
            return True

    def _retry_slot_available(self, failure: PrimaryDispatchError) -> bool:
        """Only replace the matching primary seen under lock at dispatch failure."""
        session, previous = failure.session, failure.previous
        key = session.key
        if any(
            (p.target.device_id, p.display_tag) == key for p in self.prompts.values()
        ) or any(s.key == key for s in self.stale_acknowledgements.values()):
            return False
        if current := self.acknowledgements.get(key):
            origin = session.options.origin
            prior = current.options.origin
            return bool(
                current is previous
                and not current.stop_requests
                and origin
                and prior
                and not prior.backup
                and not prior.generated_tag
                and not origin.generated_tag
                and prior.selection == origin.selection
                and (
                    not current.options.group
                    or current.options.group.winner in (None, "replaced")
                )
            )
        # A successful backup can already have retired the previous group.
        # An explicit stop or acknowledgement must not resurrect its slot.
        if previous and not (
            previous.options.group and previous.options.group.winner == "replaced"
        ):
            return False
        occupied = self.acknowledgements.keys() | {
            s.key for s in self._pending_acknowledgements.values()
        }
        return len(occupied) < MAX_PERSISTED_ACKNOWLEDGEMENTS

    def _report_replacement(
        self, old: AcknowledgementSession | None, new: AcknowledgementSession
    ) -> None:
        if old:
            self._ended(StaleAcknowledgement.from_session(old), "replaced")
        origin = new.options.origin
        if (
            not origin
            or origin.generated_tag
            or (origin.backup and not origin.immediate)
        ):
            return
        # A previous call may have reached backups alone. There is then no
        # primary on this phone whose retirement could clear the old group.
        records = [
            StaleAcknowledgement.from_session(s) for s in self.acknowledgements.values()
        ]
        records.extend(self.stale_acknowledgements.values())
        if old:
            records.append(StaleAcknowledgement.from_session(old))
        for prior in records:
            if (
                prior.tag == new.options.tag
                and prior.created_at <= new.created_at
                and origin.replaces_fallback(prior.origin)
                and prior.group
                and prior.group.claim("replaced")
            ):
                self._background(
                    self._async_finish_alert_group(prior.group, "replaced")
                )

    def _ended(self, record: StaleAcknowledgement, reason: str) -> None:
        """Report retirement separately from acknowledgement and expiry."""
        self.hass.bus.async_fire(
            EVENT_NOTIFICATION_ENDED,
            {
                "device_id": record.target.device_id,
                "tag": record.tag,
                "session_id": record.session_id,
                "group_id": record.group_id,
                "attempts": record.attempts_sent,
                "reason": reason,
            },
            context=DISPATCH_CONTEXT.get(),
        )
        group = record.group
        if (
            group
            and group.backup_started
            and record.origin
            and not record.origin.backup
            and not any(
                s.options.group is group and not s.options.origin.backup
                for s in self.acknowledgements.values()
                if s.options.origin
            )
            and not any(
                late.group is group and late.origin and not late.origin.backup
                for late in self.stale_acknowledgements.values()
            )
            and group.claim(reason)
        ):
            # Never acquire a second device lock while holding the primary's.
            self._background(self._async_finish_alert_group(group, reason))

    def _forget_late_actions(
        self, key: tuple[str, str], reason: str | None = None
    ) -> bool:
        changed = False
        for token, stale in tuple(self.stale_acknowledgements.items()):
            if stale.key == key:
                del self.stale_acknowledgements[token]
                if reason:
                    self._ended(stale, reason)
                changed = True
        return changed

    async def async_alert_records(self) -> list[StaleAcknowledgement]:
        """Snapshot addressable alerts, including retained late buttons."""
        await self._async_ensure_loaded()
        if self._prune_expired():
            await self._async_save()
        active = {**self.acknowledgements}
        active.update(
            (item.key, item) for item in self._pending_acknowledgements.values()
        )
        return [
            StaleAcknowledgement.from_session(item)
            for item in active.values()
            if not (item.options.group and item.options.group.winner)
        ] + [
            late
            for late in self.stale_acknowledgements.values()
            if late.key not in active and not (late.group and late.group.winner)
        ]

    async def async_stop_alerts(
        self, stops: list[tuple[AndroidTarget, str, str | None]]
    ) -> list[bool]:
        """Reserve selected sessions before waiting on individual phone locks."""
        selected = {sid for _, _, sid in stops if sid}
        sessions = [
            item
            for item in (
                *self.acknowledgements.values(),
                *self._pending_acknowledgements.values(),
            )
            if item.session_id in selected
        ]
        # Overlapping stop calls may be cancelled independently. Leave other
        # primary phones free to escalate when stopping just one session.
        for item in sessions:
            item.stop_requests += 1
        try:
            return await asyncio.gather(
                *(
                    self.async_stop_acknowledgement(target, tag, session_id=sid)
                    for target, tag, sid in stops
                )
            )
        finally:
            for item in sessions:
                item.stop_requests -= 1

    async def async_stop_acknowledgement(
        self, target: AndroidTarget, tag: str, *, session_id: str | None = None
    ) -> bool:
        """Stop an alert without clearing a question that now owns its tag."""
        await self._async_ensure_loaded()
        async with self._ack_locks.get((target.device_id, tag)):
            ensure_running(self._closing)
            session = self.acknowledgements.get((target.device_id, tag))
            if session is not None:
                if session_id and session.session_id != session_id:
                    return False
                return await self._async_stop_acknowledgement_locked(
                    session, clear=True, reason="stopped"
                )
            if session_id and not any(
                item.key == (target.device_id, tag) and item.session_id == session_id
                for item in self.stale_acknowledgements.values()
            ):
                return False
            if any(
                item.target.device_id == target.device_id and item.display_tag == tag
                for item in self.prompts.values()
            ):
                return False
            if self._forget_late_actions((target.device_id, tag), "stopped"):
                await self._async_save()
            await self._clear(target, tag)
            return False

    async def async_shutdown(self, *, reload_key: str | None = None) -> None:
        """Cancel tasks and listeners without network cleanup."""
        self._closing = True
        for key in self._waiters:
            self._resolve_waiter(key, {"status": "cancelled"})
        while self._unsubscribers:
            self._unsubscribers.pop()()
        requests = list(self._requests)
        for task in requests:
            task.cancel()
        if requests:
            await asyncio.gather(*requests, return_exceptions=True)
        if (
            self._restore_task is not None
            and self._restore_task is not asyncio.current_task()
            and not self._restore_task.done()
        ):
            self._restore_task.cancel()
            await asyncio.gather(self._restore_task, return_exceptions=True)
        async with self._load_lock:
            pass
        for lock in self._ack_locks.active():
            async with lock:
                pass
        await self._cancel_repeat_tasks()
        if reload_key and self._loaded:
            self._handover(reload_key)
        self.acknowledgements.clear()
        self._pending_acknowledgements.clear()
        self.prompts.clear()
        self.confirmations.clear()
        self.stale_acknowledgements.clear()

    async def _cancel_repeat_tasks(self) -> None:
        sessions = list(self.acknowledgements.values())
        for session in sessions:
            session.stop_event.set()
            if session.task is not None and not session.task.done():
                session.task.cancel()
        tasks = [session.task for session in sessions if session.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _handover(self, key: str) -> None:
        """Bridge a config-entry reload without writing private content to disk."""
        # Merge pending sends with live owners under the same rules as disk
        # storage. Re-reading retired disk rows could resurrect stopped alerts.
        snapshot = self._saved_alerts(in_memory=True)
        self.hass.data[key] = snapshot

        def forget() -> None:
            if self.hass.data.get(key) is snapshot:
                self.hass.data.pop(key, None)

        self.hass.loop.call_later(60, forget)

    async def _async_repeat_acknowledgement(
        self, session: AcknowledgementSession, *, resumed: bool = False
    ) -> None:
        """Use the original schedule, skipping missed slots after downtime."""
        if resumed:
            await self._startup.wait()
            self._launch_backups(session.options)
        options = session.options
        while not session.stop_event.is_set():
            session.rescheduled.clear()
            due = min(session.next_due, session.expires_at)
            try:
                await asyncio.wait_for(
                    session.rescheduled.wait(), timeout=max(0, due - time.time())
                )
            except TimeoutError:
                pass
            else:
                continue
            async with self._ack_locks.get(session.key):
                if (
                    self._closing
                    or self.acknowledgements.get(session.key) is not session
                    or (options.group and options.group.winner)
                ):
                    return
                # A stop can queue behind this reminder on the same lock.
                # Yield the slot to it before sending or adding a backup.
                if session.rescheduled.is_set() or session.stop_requests:
                    continue
                now = time.time()
                session.advance_schedule(now)
                if session.next_slot >= session.slot_limit or now >= session.expires_at:
                    await self._async_expire_locked(session)
                    return
                session.snoozed = False
                self._reserve_backups(session)
                # Record the consumed slot and any queued escalation together
                # before a push or final spoken alert can reach the phone.
                session.next_slot += 1
                session.attempts_sent += 1
                session.offer_snooze(now)
                await self._async_save()
                if self._closing or (options.group and options.group.winner):
                    return
                if session.stop_requests:
                    continue
                self._launch_backups(options)
                await self._async_repeat_once(session)

    def _reserve_backups(self, session: AcknowledgementSession) -> None:
        """Reserve one escalation across all primaries before yielding to a send."""
        options = session.options
        group, origin = options.group, options.origin
        if (
            not group
            or group.winner
            or group.backup_started
            or not origin
            or not options.backup_targets
            or session.extra_reminder
            or session.next_slot < options.backup_after
        ):
            return
        group.backup_started = True
        group.backup_plan = BackupPlan(
            session.created_at,
            session.schedule_shift + session.next_slot * options.repeat_interval,
            options.max_attempts - session.next_slot,
            {target.device_id for target in options.backup_targets},
        )

    def _launch_backups(self, options: AcknowledgementOptions) -> None:
        """Launch unfinished work once, even when several primaries resume."""
        group, origin = options.group, options.origin
        if (
            self._closing
            or not options.backup_targets
            or not origin
            or not group
            or group.winner
            or not (plan := group.backup_plan)
            or plan.launched
        ):
            return
        plan.launched = True
        # A backup joins only the remaining slots. Never inherit recursive
        # escalation or permission to broadcast speech on a different phone.
        backup = replace(
            options,
            origin=replace(origin, backup=True),
            max_attempts=plan.remaining,
            backup_targets=(),
            backup_after=0,
            escalation_speech=False,
        )
        for target in options.backup_targets:
            if target.device_id in plan.pending:
                self._background(self._async_join_backup(target, backup, plan))

    async def _async_join_backup(
        self,
        target: AndroidTarget,
        options: AcknowledgementOptions,
        plan: BackupPlan,
    ) -> None:
        """Acquire the backup's own lock without delaying a primary reminder."""
        try:
            await self.async_start_acknowledgement(
                target, options, started_at=plan.started_at, schedule_shift=plan.shift
            )
        except Exception:  # noqa: BLE001 - a backup cannot interrupt primary repeats
            if target.device_id in plan.pending and not self._closing:
                plan.pending.discard(target.device_id)
                await self._async_save()
            if (
                not self._closing
                and not (options.group and options.group.winner)
                and self._has_active_primary(options.group)
            ):
                _LOGGER.warning(
                    "Could not dispatch a backup alert to %s",
                    target.device_name,
                    exc_info=True,
                )

    async def _async_repeat_once(self, session: AcknowledgementSession) -> None:
        options = session.options
        final = session.next_slot == options.max_attempts
        try:
            await self._send_acknowledgement_attempt(session)
        except Exception:  # noqa: BLE001 - later attempts remain useful
            _LOGGER.warning(
                "Managed notification attempt failed for %s",
                session.target.device_name,
                exc_info=True,
            )
        if (
            final
            and options.escalation_speech
            and not session.stop_requests
            and not self._closing
            and not (options.group and options.group.winner)
        ):
            try:
                await self._send(
                    session.target, tts_payload(options.message, "alarm_max")
                )
            except Exception:  # noqa: BLE001 - expiry must still run
                _LOGGER.warning(
                    "Could not speak final alert on %s",
                    session.target.device_name,
                    exc_info=True,
                )

    def _fire_expired(self, stale: StaleAcknowledgement, reason: str) -> None:
        self.hass.bus.async_fire(
            EVENT_NOTIFICATION_EXPIRED,
            {
                "device_id": stale.target.device_id,
                "session_id": stale.session_id,
                "tag": stale.tag,
                "attempts": stale.attempts_sent,
                "reason": reason,
                **({"group_id": stale.group_id} if stale.group_id else {}),
            },
            context=DISPATCH_CONTEXT.get(),
        )

    def _retain_button(self, late: StaleAcknowledgement) -> None:
        self.stale_acknowledgements[late.action_token] = late
        while len(self.stale_acknowledgements) > MAX_PERSISTED_ACKNOWLEDGEMENTS:
            self.stale_acknowledgements.pop(next(iter(self.stale_acknowledgements)))

    async def _async_expire_locked(self, session: AcknowledgementSession) -> None:
        """Stop repeating while keeping the final button actionable by default."""
        late = StaleAcknowledgement.from_session(session)
        session.stop_event.set()
        self._remove_acknowledgement_if_current(session)
        if not session.options.clear_on_expiry:
            self._retain_button(late)
        await self._async_save()
        reason = (
            "attempts_exhausted"
            if session.attempts_sent >= session.options.max_attempts
            else "deadline_reached"
        )
        if not session.already_expired:
            self._fire_expired(late, reason)
        if session.options.clear_on_expiry and not self._closing:
            await self._clear(late.target, late.tag)

    async def _send_acknowledgement_attempt(
        self, session: AcknowledgementSession
    ) -> None:
        channel = session.options.channel
        next_slot = session.next_slot
        if next_slot == session.slot_limit and session.options.escalation_channel:
            channel = session.options.escalation_channel
        data = {
            "tag": session.options.tag,
            "channel": channel,
            "importance": "high",
            # Each attempt can queue until its successor is due. Avoid piling
            # up stale copies or expiring the last attempt at dispatch.
            "priority": "high",
            "ttl": session.attempt_ttl_ms(time.time()),
            "sticky": "true",
            "actions": [
                {
                    "action": session.action_token,
                    "title": session.options.acknowledgement_label,
                }
            ],
        }
        duration = session.options.snooze_duration
        if duration and next_slot in session.available_snoozes:
            delay = (
                f"{duration / 60:g} min" if duration % 60 == 0 else f"{duration:g} sec"
            )
            data["actions"].append(
                {
                    "action": session.snooze_action(next_slot),
                    "title": session.options.snooze_label or f"Remind me in {delay}",
                }
            )
        await self._send(
            session.target,
            {
                "title": session.options.title,
                "message": session.options.message,
                "data": data,
            },
        )

    async def _async_handle_action(self, event: Event) -> None:
        await self._async_ensure_loaded()
        if self._closing:
            return
        if self._prune_expired():
            await self._async_save()
        action = event.data.get("action")
        if not isinstance(action, str):
            return
        if action.startswith(NOTIFICATION_ACTION_PREFIX):
            await self._async_handle_prompt_action(action, event)
            return
        if action.startswith(SNOOZE_ACTION_PREFIX):
            await self._async_handle_snooze(action, event)
            return
        if action.startswith(ACK_NOTIFICATION_ACTION_PREFIX):
            await self._async_handle_acknowledgement(action, event)

    def _active_token(self, token: str) -> AcknowledgementSession | None:
        return next(
            (
                item
                for item in self.acknowledgements.values()
                if item.action_token == token
            ),
            self._pending_acknowledgements.get(token),
        )

    def _snooze_owner(
        self, key: tuple[str, str], action: str, token: str, now: float
    ) -> AcknowledgementSession | None:
        """Check ownership again under the tag lock before consuming a button."""
        session = self.acknowledgements.get(key)
        late = self.stale_acknowledgements.get(action)
        if (
            session is None
            and late
            and len(self.acknowledgements) < MAX_PERSISTED_ACKNOWLEDGEMENTS
        ):
            session = late.reminder_session()
        if self._closing or session is None or session.action_token != action:
            return None
        options = session.options
        if (
            (options.group and options.group.winner)
            or not options.snooze_duration
            or session.snoozed
            or session.next_slot > options.max_attempts
            or (options.clear_on_expiry and now >= session.expires_at)
            or now + options.snooze_duration >= session.created_at + SESSION_TTL
        ):
            return None
        slot = next(
            (n for n in session.available_snoozes if token == session.snooze_action(n)),
            None,
        )
        if slot is None:
            return None
        session.available_snoozes.remove(slot)
        session.snooze(now)
        if session.already_expired:
            session.available_snoozes.clear()
            del self.stale_acknowledgements[action]
            self.acknowledgements[key] = session
            self._schedule_alert(session)
        return session

    async def _async_handle_snooze(self, token: str, event: Event) -> None:
        """Accept each issued button once, including a delayed earlier push."""
        _, _, action = token.removeprefix(SNOOZE_ACTION_PREFIX).partition("_")
        owner = self._active_token(action) or self.stale_acknowledgements.get(action)
        if owner is None or event.data.get("webhook_id") not in (
            None,
            owner.target.webhook_id,
        ):
            return
        async with self._ack_locks.get(owner.key):
            now = time.time()
            session = self._snooze_owner(owner.key, action, token, now)
            if session is None:
                return
            options = session.options
            await self._async_save()
            record = StaleAcknowledgement.from_session(session)
            self.hass.bus.async_fire(
                EVENT_NOTIFICATION_SNOOZED,
                {
                    "device_id": session.target.device_id,
                    "session_id": session.session_id,
                    "tag": options.tag,
                    "attempts": session.attempts_sent,
                    "snoozed_until": datetime.fromtimestamp(
                        session.next_due, UTC
                    ).isoformat(),
                    **({"group_id": record.group_id} if record.group_id else {}),
                },
                context=DISPATCH_CONTEXT.get(),
            )
            if not self._closing:
                await self._clear(session.target, options.tag, before=session.next_due)

    async def _async_handle_prompt_action(self, token: str, event: Event) -> None:
        match = next(
            (
                (session_id, session, session.actions_by_token[token])
                for session_id, session in self.prompts.items()
                if token in session.actions_by_token
            ),
            None,
        )
        if match is None:
            return
        session_id, session, action_id = match
        if session.closed or event.data.get("webhook_id") not in (
            None,
            session.target.webhook_id,
        ):
            return
        group = session.group
        if group and not group.claim(session_id):
            return
        event_data: dict[str, Any] = {
            "device_id": session.target.device_id,
            "session_id": session.session_id,
            "action_id": action_id,
            "tag": session.tag,
        }
        if isinstance(event.data.get("reply_text"), str):
            event_data["response_text"] = event.data["reply_text"]
        if group:
            event_data["group_id"] = group.group_id
            self._resolve_waiter(group.group_id, {"status": "answered", **event_data})
        self.hass.bus.async_fire(
            EVENT_NOTIFICATION_ACTION,
            event_data,
            context=DISPATCH_CONTEXT.get(),
        )
        if group:
            await self.async_end_question(group)
        elif not session.multiple:
            session.closed = True
            await self._async_save()
            if not session.pending:
                await self._async_close_prompt(session)

    async def async_end_question(self, group: ResponseGroup) -> None:
        """Retire all group tokens before awaiting cleanup on any device."""
        if group.winner is None:
            group.winner = "cancelled"
        members = [
            item
            for item in self.prompts.values()
            if item.group is group and not item.closed
        ]
        for item in members:
            item.closed = True
        if not group.transient:
            await self._async_save()
        await asyncio.gather(
            *(self._async_close_prompt(item) for item in members if not item.pending)
        )

    async def _async_close_prompt(self, session: PromptSession) -> None:
        """Allow Companion's inline reply repost, then clear only the same tag owner."""
        tag = session.display_tag
        if not tag or not (session.group or session.text_input or session.sticky):
            self.prompts.pop(session.session_id, None)
            return
        if session.text_input:
            await asyncio.sleep(REPLY_CLEAR_DELAY)
        async with self._ack_locks.get((session.target.device_id, tag)):
            if (
                not self._closing
                and self.prompts.pop(session.session_id, None) is session
            ):
                await self._clear(session.target, tag)

    async def async_test_phone(
        self, target: AndroidTarget, wait_seconds: float
    ) -> dict[str, Any]:
        """Measure Companion round trip with a fresh, self-expiring notification."""
        session_id = uuid4().hex
        tag = f"adc_test_{session_id}"
        body = {
            "title": "Android Device Control",
            "message": "Testing notification delivery",
            "data": {**IMMEDIATE_DELIVERY, "tag": tag, "timeout": 10},
        }
        start = time.monotonic()
        try:
            result = await self.async_wait_for_response(
                session_id,
                partial(
                    self.async_send_confirmed, target, body, tag, session_id=session_id
                ),
                wait_seconds,
            )
        finally:
            self.confirmations.pop(session_id, None)
        received_at = result.get("received_at")
        return {
            "device_id": target.device_id,
            "device_name": target.device_name,
            "session_id": session_id,
            "status": result["status"],
            "received": received_at is not None,
            "latency_ms": round((received_at - start) * 1000)
            if received_at is not None
            else None,
        }

    async def _async_handle_received(self, event: Event) -> None:
        """Translate only confirmations requested by this integration."""
        await self._async_ensure_loaded()
        session_id = receipt_id(event)
        if not session_id or (session := self.confirmations.get(session_id)) is None:
            return
        if event.data.get("webhook_id") not in (None, session.target.webhook_id):
            return
        del self.confirmations[session_id]
        if session.created_at < time.time() - SESSION_TTL:
            await self._async_save()
            return
        received_at = time.monotonic()
        if session.question:
            session.question.deliveries[session.target.device_id].update(
                received=True, latency_ms=round((received_at - session.started) * 1000)
            )
        else:
            self._resolve_waiter(
                session_id, {"status": "received", "received_at": received_at}
            )
            await self._async_save()
        self.hass.bus.async_fire(
            EVENT_NOTIFICATION_RECEIVED,
            {
                "device_id": session.target.device_id,
                "tag": session.tag,
                "session_id": session.session_id,
            },
            context=DISPATCH_CONTEXT.get(),
        )

    async def _async_handle_acknowledgement(self, token: str, event: Event) -> None:
        session = self._active_token(token)
        late = (
            StaleAcknowledgement.from_session(session)
            if session
            else self.stale_acknowledgements.get(token)
        )
        if late is None or event.data.get("webhook_id") not in (
            None,
            late.target.webhook_id,
        ):
            return
        async with self._ack_locks.get(late.key):
            if self._closing:
                return
            if self.acknowledgements.get(late.key) is session and session is not None:
                late = StaleAcknowledgement.from_session(session)
            elif (saved := self.stale_acknowledgements.get(token)) is not None:
                late = saved
                session = None
            else:
                return
            if late.group and not late.group.claim(late.session_id):
                return
            if session:
                await self._async_stop_acknowledgement_locked(session, clear=False)
            else:
                del self.stale_acknowledgements[token]
                await self._async_save()
            # Claim and persist the whole group before announcing the winner.
            # Network cleanup can take seconds per phone and must not delay it.
            self._fire_acknowledged(late)
            siblings = (
                self._background(self._async_finish_alert_group(late.group))
                if late.group and not self._closing
                else None
            )
            if not self._closing:
                await self._clear(late.target, late.tag)
        if siblings:
            await siblings

    def _fire_acknowledged(self, late: StaleAcknowledgement) -> None:
        self.hass.bus.async_fire(
            EVENT_NOTIFICATION_ACKNOWLEDGED,
            {
                "device_id": late.target.device_id,
                "session_id": late.session_id,
                "tag": late.tag,
                "attempts": late.attempts_sent,
                **({"group_id": late.group_id} if late.group_id else {}),
                **({"reconciled_after_restart": True} if late.restored else {}),
            },
            context=DISPATCH_CONTEXT.get(),
        )

    async def _async_finish_alert_group(
        self, group: ResponseGroup, reason: str | None = None
    ) -> None:
        """Clear siblings outside the winner lock. Recheck ownership under each lock."""
        siblings = [
            session
            for session in self.acknowledgements.values()
            if session.options.group is group
        ]
        await asyncio.gather(
            *(
                self._async_stop_acknowledgement(s, clear=True, reason=reason)
                for s in siblings
            )
        )
        for token, late in tuple(self.stale_acknowledgements.items()):
            if late.group is not group:
                continue
            async with self._ack_locks.get(late.key):
                if (
                    not self._closing
                    and self.stale_acknowledgements.pop(token, None) is late
                ):
                    if reason:
                        self._ended(late, reason)
                    await self._clear(late.target, late.tag)
        await self._async_save()

    async def _async_stop_acknowledgement(
        self,
        session: AcknowledgementSession,
        *,
        clear: bool,
        reason: str | None = None,
    ) -> bool:
        async with self._ack_locks.get(session.key):
            return await self._async_stop_acknowledgement_locked(
                session, clear=clear and not self._closing, reason=reason
            )

    async def _async_stop_acknowledgement_locked(
        self,
        session: AcknowledgementSession,
        *,
        clear: bool,
        reason: str | None = None,
    ) -> bool:
        """Clear only while this session still owns its target and tag."""
        if self.acknowledgements.get(session.key) is not session:
            return False
        session.stop_event.set()
        self._remove_acknowledgement_if_current(session)
        if reason:
            self._ended(StaleAcknowledgement.from_session(session), reason)
        # A reload can start while the phone's clear is in flight. Commit
        # retirement first so the next manager cannot resume an answered alert.
        try:
            await self._async_save()
        finally:
            try:
                task = session.task
                if task is not None and task is not asyncio.current_task():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            finally:
                if clear and not self._closing:
                    await self._clear(session.target, session.options.tag)
        return True

    def _prune_expired(self) -> bool:
        """Apply the same token lifetime during uptime and after restart."""
        cutoff = time.time() - SESSION_TTL
        changed = False
        for sessions in (
            self.prompts,
            self.confirmations,
            self.stale_acknowledgements,
        ):
            for key, session in list(sessions.items()):
                if session.created_at < cutoff:
                    sessions.pop(key, None)
                    changed = True
        return changed

    async def _clear(
        self, target: AndroidTarget, tag: str, *, before: float | None = None
    ) -> None:
        delivery = {**CLEAR_DELIVERY, "tag": tag}
        if before is not None:
            # Do not let a queued snooze clear outlive the reminder.
            delivery["ttl"] = max(1, int((before - time.time() - 1) * 1000))
        try:
            await self._send(
                target,
                payload("clear_notification", delivery),
            )
        except Exception:  # noqa: BLE001 - best-effort reconciliation
            _LOGGER.warning(
                "Could not clear managed notification for %s",
                target.device_name,
                exc_info=True,
            )

    async def _async_handle_hass_stop(self, _event: Event) -> None:
        await self.async_shutdown()

    def _remove_acknowledgement_if_current(
        self, session: AcknowledgementSession
    ) -> None:
        if self.acknowledgements.get(session.key) is session:
            self.acknowledgements.pop(session.key, None)


def get_notification_manager(
    hass: HomeAssistant, send: SendNotification
) -> NotificationManager:
    """Return the integration-wide notification manager."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    manager = domain_data.get(DATA_NOTIFICATION_MANAGER)
    if manager is None:
        manager = NotificationManager(hass, send)
        if entry := domain_data.get(DATA_CONFIG_ENTRY):
            manager.reload_alerts = hass.data.pop(
                reload_cache_key(entry.entry_id), None
            )
        manager.async_register()
        domain_data[DATA_NOTIFICATION_MANAGER] = manager
    return manager


def reload_cache_key(entry_id: str) -> str:
    """Scope reload handover to the same entry in this HA process."""
    return f"{DOMAIN}_reload_{entry_id}"


async def async_remove_notification_manager(hass: HomeAssistant) -> None:
    """Shut down and discard all ephemeral notification state."""
    domain_data = hass.data.get(DOMAIN, {})
    manager = domain_data.pop(DATA_NOTIFICATION_MANAGER, None)
    if manager is not None:
        entry = domain_data.get(DATA_CONFIG_ENTRY)
        key = (
            reload_cache_key(entry.entry_id)
            if entry and not entry.disabled_by and not hass.is_stopping
            else None
        )
        await manager.async_shutdown(reload_key=key)
    if not domain_data:
        hass.data.pop(DOMAIN, None)
