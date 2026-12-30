"""Check backup selection, group ownership, schedules and recovery."""

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.android_device_control import notifications
from custom_components.android_device_control.const import (
    EVENT_NOTIFICATION_ACKNOWLEDGED,
    EVENT_NOTIFICATION_EXPIRED,
    EVENT_NOTIFICATION_SNOOZED,
)
from custom_components.android_device_control.device import AndroidTarget
from custom_components.android_device_control.notifications import NotificationManager
from custom_components.android_device_control.sessions import AlertOrigin, ResponseGroup

from .test_alerts import answer
from .test_notifications import FakeHass, FakeStore, Recorder, ack_options
from .test_session_lifecycle import PHONE, TABLET

BACKUP = AndroidTarget("backup", "Backup", "webhook-backup", "mobile_app_backup")


async def advance(manager, monkeypatch, when):
    """Advance the wall clock and wake waits without real minute-long sleeps."""
    monkeypatch.setattr(notifications.time, "time", lambda: when)
    for item in tuple(manager.acknowledgements.values()):
        item.rescheduled.set()
    for _ in range(12):
        await asyncio.sleep(0)


def options(**kwargs):
    group = ResponseGroup()
    return ack_options(
        origin=AlertOrigin(group.group_id, "original", False),
        group=group,
        backup_targets=(BACKUP,),
        backup_after=1,
        repeat_interval=60,
        max_attempts=3,
        resume_after_restart=True,
        escalation_channel="Loud",
        **kwargs,
    )


@pytest.mark.parametrize("restart", ["before", "after", "never"])
async def test_multiple_primaries_escalate_once_and_backup_can_acknowledge(
    monkeypatch, restart
):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        opts = options()
        first = await manager.async_start_acknowledgement(PHONE, opts)
        await manager.async_start_acknowledgement(TABLET, opts)
        if restart == "before":
            await manager.async_shutdown()
            manager = NotificationManager(hass, recorder.send, store)
            await manager._async_ensure_loaded()
        await advance(manager, monkeypatch, first.created_at + 61)
        assert [t for t, _ in recorder.calls].count(BACKUP) == 1
        joined = manager.acknowledgements[(BACKUP.device_id, "door")]
        assert joined.options.max_attempts == 2
        assert joined.options.origin.backup
        assert not joined.options.backup_targets
        assert joined.options.group is manager.acknowledgements[first.key].options.group
        if restart == "after":
            await manager.async_shutdown()
            manager = NotificationManager(hass, recorder.send, store)
            await manager._async_ensure_loaded()
        await advance(manager, monkeypatch, first.created_at + 123)
        backup_alerts = [body for t, body in recorder.calls if t == BACKUP]
        assert [body["data"]["channel"] for body in backup_alerts] == [
            "Important",
            "Loud",
        ]
        assert (
            backup_alerts[0]["data"]["actions"] == backup_alerts[1]["data"]["actions"]
        )
        await manager._async_handle_action(answer(joined))
        await manager._async_handle_action(answer(first))
        assert not manager.acknowledgements
        assert not store.data["acknowledgements"]
        assert [name for name, _ in hass.bus.fired] == [EVENT_NOTIFICATION_ACKNOWLEDGED]
        assert hass.bus.fired[0][1]["group_id"] == opts.group.group_id
        assert hass.bus.fired[0][1]["device_id"] == BACKUP.device_id
        assert {
            t for t, b in recorder.calls if b["message"] == "clear_notification"
        } == {PHONE, TABLET, BACKUP}
    finally:
        await manager.async_shutdown()


async def test_snooze_delays_escalation_and_early_ack_prevents_it(monkeypatch):
    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send)
    try:
        first = await manager.async_start_acknowledgement(
            PHONE, options(snooze_duration=600)
        )
        await manager._async_handle_action(
            SimpleNamespace(data={"action": first.snooze_action(1)})
        )
        await advance(manager, monkeypatch, first.created_at + 65)
        assert not first.options.group.backup_started
        await manager._async_handle_action(answer(first))
        await advance(manager, monkeypatch, first.created_at + 610)
        assert [t for t, _ in recorder.calls] == [PHONE, PHONE, PHONE]
    finally:
        await manager.async_shutdown()


async def test_winner_during_backup_dispatch_retires_late_button(monkeypatch):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    seen, release = asyncio.Event(), asyncio.Event()

    async def hold(target, body):
        if target == BACKUP and body["message"] != "clear_notification":
            seen.set()
            await release.wait()
        await recorder.send(target, body)

    manager = NotificationManager(hass, hold, store)
    try:
        primary = await manager.async_start_acknowledgement(PHONE, options())
        await advance(manager, monkeypatch, primary.created_at + 61)
        assert seen.is_set()
        await asyncio.wait_for(manager._async_handle_action(answer(primary)), 2)
        assert not store.data["acknowledgements"]
        release.set()
        await asyncio.gather(*manager._requests)
        assert not manager.acknowledgements
        assert recorder.calls[-1][0] == BACKUP
        assert recorder.calls[-1][1]["message"] == "clear_notification"
    finally:
        release.set()
        await manager.async_shutdown()


async def test_failed_backup_does_not_cancel_primary(monkeypatch, caplog):
    recorder = Recorder()

    async def send(target, body):
        if target == BACKUP and not any(t == BACKUP for t, _ in recorder.calls):
            recorder.calls.append((target, body))
            raise OSError("Backup offline")
        await recorder.send(target, body)

    manager = NotificationManager(FakeHass(), send)
    try:
        first = await manager.async_start_acknowledgement(PHONE, options())
        await advance(manager, monkeypatch, first.created_at + 61)
        assert "Could not dispatch a backup alert" in caplog.text
        assert len(manager.acknowledgements) == 2
        await advance(manager, monkeypatch, first.created_at + 121)
        assert len([t for t, _ in recorder.calls if t == BACKUP]) == 2
        assert first.attempts_sent == 3
    finally:
        await manager.async_shutdown()


async def test_restart_near_next_repeat_preserves_delivery_and_backup_deadlines(
    monkeypatch,
):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    first = await manager.async_start_acknowledgement(PHONE, options())
    await manager.async_shutdown()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        now = first.created_at + 118
        monkeypatch.setattr(notifications.time, "time", lambda: now)
        await manager._async_ensure_loaded()
        await advance(manager, monkeypatch, now)
        assert {t for t, _ in recorder.calls[1:]} == {PHONE, BACKUP}
        for target, body in recorder.calls[1:]:
            assert body["data"]["ttl"] == 2_000
            active = manager.acknowledgements[(target.device_id, "door")]
            assert active.next_due == now + 2
            assert active.expires_at == first.expires_at
        await manager.async_shutdown()
        manager = NotificationManager(hass, recorder.send, store)
        await manager._async_ensure_loaded()
        await advance(manager, monkeypatch, now + 2)
        assert len(recorder.calls) == 5
        assert {t for t, _ in recorder.calls[-2:]} == {PHONE, BACKUP}
        assert all(b["data"]["channel"] == "Loud" for _, b in recorder.calls[-2:])
        await advance(manager, monkeypatch, first.expires_at)
        assert not manager.acknowledgements
    finally:
        await manager.async_shutdown()


async def test_backup_waiting_on_another_tag_owner_skips_missed_slot(monkeypatch):
    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send)
    try:
        async with manager._ack_locks.get((BACKUP.device_id, "door")):
            first = await manager.async_start_acknowledgement(PHONE, options())
            await advance(manager, monkeypatch, first.created_at + 61)
            assert all(t != BACKUP for t, _ in recorder.calls)
            await advance(manager, monkeypatch, first.created_at + 143)
        await asyncio.gather(*manager._requests)
        sent = [body for t, body in recorder.calls if t == BACKUP]
        assert len(sent) == 1
        assert sent[0]["data"]["channel"] == "Loud"
        assert sent[0]["data"]["ttl"] == 3_600_000
        joined = manager.acknowledgements[(BACKUP.device_id, "door")]
        assert joined.attempts_sent == 1
        assert joined.next_due == first.expires_at
    finally:
        await manager.async_shutdown()


async def test_restart_does_not_duplicate_dispatched_repeat(monkeypatch):
    """Simulate abrupt shutdown by recovering the persisted snapshot during a send."""
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    release = asyncio.Event()

    async def hold(target, body):
        await recorder.send(target, body)
        if len(recorder.calls) == 2:
            await release.wait()

    manager = NotificationManager(hass, hold, store)
    try:
        first = await manager.async_start_acknowledgement(
            PHONE,
            ack_options(
                repeat_interval=60,
                max_attempts=3,
                snooze_duration=120,
                resume_after_restart=True,
            ),
        )
        await advance(manager, monkeypatch, first.created_at + 61)
        assert len(recorder.calls) == 2
        recovered = NotificationManager(
            hass, recorder.send, FakeStore(deepcopy(store.data))
        )
        try:
            await recovered._async_ensure_loaded()
            await advance(recovered, monkeypatch, first.created_at + 62)

            assert len(recorder.calls) == 2
            snooze = recorder.calls[1][1]["data"]["actions"][1]
            await recovered._async_handle_action(SimpleNamespace(data=snooze))
            assert recovered.acknowledgements[first.key].snoozed
            await advance(recovered, monkeypatch, first.created_at + 183)
            assert [b["message"] for _, b in recorder.calls[2:]] == [
                "clear_notification",
                first.options.message,
            ]
        finally:
            await recovered.async_shutdown()
    finally:
        release.set()
        await manager.async_shutdown()


async def test_retained_backup_does_not_block_next_incident(monkeypatch):
    """Escalate two separate incidents with the same explicit tag."""
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        first = await manager.async_start_acknowledgement(
            PHONE, options(message="first incident")
        )
        await advance(manager, monkeypatch, first.created_at + 61)
        await advance(manager, monkeypatch, first.created_at + 181)
        assert not manager.acknowledgements
        previous = next(
            item
            for item in manager.stale_acknowledgements.values()
            if item.target == BACKUP
        )
        await manager.async_shutdown()
        manager = NotificationManager(hass, recorder.send, store)
        second = await manager.async_start_acknowledgement(
            PHONE, options(message="second incident")
        )
        await advance(manager, monkeypatch, second.created_at + 61)
        sent = [body["message"] for t, body in recorder.calls if t == BACKUP]

        assert "second incident" in sent
        await manager._async_handle_action(answer(previous))
        assert not any(b["message"] == "clear_notification" for _, b in recorder.calls)
        await manager._async_handle_action(
            answer(manager.acknowledgements[previous.key])
        )
        assert not manager.acknowledgements
    finally:
        await manager.async_shutdown()


async def test_reload_recovers_queued_backup(monkeypatch):
    """Block the backup tag, reload after scheduling and allow one more slot."""
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    first = await manager.async_start_acknowledgement(PHONE, options())
    async with manager._ack_locks.get((BACKUP.device_id, "door")):
        await advance(manager, monkeypatch, first.created_at + 61)

        assert first.options.group.backup_started
        assert all(t != BACKUP for t, _ in recorder.calls)
        shutdown = asyncio.create_task(manager.async_shutdown())
        for _ in range(10):
            await asyncio.sleep(0)
    await shutdown
    restored = NotificationManager(hass, recorder.send, store)
    try:
        await restored._async_ensure_loaded()
        await advance(restored, monkeypatch, first.created_at + 121)

        assert any(t == BACKUP for t, _ in recorder.calls)
    finally:
        await restored.async_shutdown()


@pytest.mark.parametrize("protected", ["active", "other_selection", "primary"])
async def test_backup_cannot_replace_unrelated_owner(monkeypatch, protected):
    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send)
    try:
        if protected == "other_selection":
            prior = options()
            first = await manager.async_start_acknowledgement(
                TABLET, replace(prior, origin=replace(prior.origin, selection="other"))
            )
            await advance(manager, monkeypatch, first.created_at + 61)
            old = manager.acknowledgements[(BACKUP.device_id, "door")]
            await advance(manager, monkeypatch, first.created_at + 181)
        else:
            old = await manager.async_start_acknowledgement(
                BACKUP,
                ack_options(
                    max_attempts=1,
                    repeat_interval=60 if protected == "primary" else 3600,
                ),
            )
            await advance(manager, monkeypatch, old.created_at + 61)
        first = await manager.async_start_acknowledgement(PHONE, options(message="new"))
        await advance(manager, monkeypatch, first.created_at + 61)
        assert not any(
            t == BACKUP and body["message"] == "new" for t, body in recorder.calls
        )
        assert any(
            item.session_id == old.session_id
            for item in await manager.async_alert_records()
        )
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("stop_joined", [True, False])
async def test_partial_backup_recovery_preserves_joined_and_stopped_devices(
    monkeypatch, stop_joined
):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    first = await manager.async_start_acknowledgement(
        PHONE, replace(options(), backup_targets=(BACKUP, TABLET))
    )
    async with manager._ack_locks.get((TABLET.device_id, "door")):
        await advance(manager, monkeypatch, first.created_at + 61)
        joined = manager.acknowledgements[(BACKUP.device_id, "door")]
        if stop_joined:
            await manager.async_stop_acknowledgement(BACKUP, "door")
        snapshot = deepcopy(store.data)
        shutdown = asyncio.create_task(manager.async_shutdown())
        for _ in range(10):
            await asyncio.sleep(0)
    await shutdown
    recorder.calls.clear()
    restored = NotificationManager(hass, recorder.send, FakeStore(snapshot))
    try:
        await restored._async_ensure_loaded()
        await advance(restored, monkeypatch, first.created_at + 80)
        assert [target for target, _ in recorder.calls] == [TABLET]
        assert (joined.key in restored.acknowledgements) is not stop_joined
        if not stop_joined:
            assert restored.acknowledgements[joined.key].session_id == joined.session_id
        await advance(restored, monkeypatch, first.created_at + 121)
        assert [target for target, _ in recorder.calls].count(BACKUP) == int(
            not stop_joined
        )
        assert [target for target, _ in recorder.calls].count(TABLET) == 2
        await restored._async_handle_action(answer(first))
        assert not restored.acknowledgements
    finally:
        await restored.async_shutdown()


async def test_stop_during_repeat_save_prevents_push_and_speech(monkeypatch):
    writing, release = asyncio.Event(), asyncio.Event()

    class HeldStore(FakeStore):
        async def async_save(self, data):
            await super().async_save(data)
            if any(row["attempts_sent"] == 2 for row in data["acknowledgements"]):
                writing.set()
                await release.wait()

    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send, HeldStore())
    try:
        session = await manager.async_start_acknowledgement(
            PHONE, replace(options(), max_attempts=2, escalation_speech=True)
        )
        await advance(manager, monkeypatch, session.created_at + 61)
        assert writing.is_set()
        stop = asyncio.create_task(
            manager.async_stop_alerts([(PHONE, "door", session.session_id)])
        )
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(stop, timeout=2) == [True]
        await asyncio.gather(*manager._requests)
        assert [b["message"] for _, b in recorder.calls] == [
            session.options.message,
            "clear_notification",
        ]
    finally:
        release.set()
        await manager.async_shutdown()


@pytest.mark.parametrize("restart", ["never", "before", "after"])
async def test_one_reminder_from_retained_snooze(monkeypatch, restart):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        session = await manager.async_start_acknowledgement(
            PHONE,
            ack_options(
                snooze_duration=120,
                repeat_interval=60,
                max_attempts=2,
                escalation_speech=True,
            ),
        )
        event = SimpleNamespace(data=recorder.calls[0][1]["data"]["actions"][1])
        start = session.created_at
        await advance(manager, monkeypatch, start + 61)
        await advance(manager, monkeypatch, start + 121)
        assert not manager.acknowledgements
        assert "Check the door" not in json.dumps(store.data)
        if restart == "before":
            await manager.async_shutdown()
            manager = NotificationManager(hass, recorder.send, store)
            await manager._async_ensure_loaded()
        await manager._async_handle_action(
            SimpleNamespace(data={**event.data, "webhook_id": "wrong"})
        )
        assert not manager.acknowledgements
        await asyncio.gather(
            manager._async_handle_action(event), manager._async_handle_action(event)
        )
        assert manager.acknowledgements[session.key].snoozed
        assert "Check the door" not in json.dumps(store.data)
        if restart == "after":
            await manager.async_shutdown()
            manager = NotificationManager(hass, recorder.send, store)
            await manager._async_ensure_loaded()
        await advance(manager, monkeypatch, start + 242)
        assert recorder.calls[-1][1]["message"] == (
            "Check the door"
            if restart == "never"
            else "A snoozed alert needs attention."
        )
        assert len(recorder.calls[-1][1]["data"]["actions"]) == 1
        await advance(manager, monkeypatch, start + 305)
        await manager._async_handle_action(event)
        assert not manager.acknowledgements
        assert [e for e, _ in hass.bus.fired] == [
            EVENT_NOTIFICATION_EXPIRED,
            EVENT_NOTIFICATION_SNOOZED,
        ]
        await manager._async_handle_action(answer(session))
        assert hass.bus.fired[-1][0] == EVENT_NOTIFICATION_ACKNOWLEDGED
    finally:
        await manager.async_shutdown()
