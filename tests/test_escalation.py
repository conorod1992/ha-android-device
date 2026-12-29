"""Check backup selection, group ownership, schedules and recovery."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.android_device_control import notifications
from custom_components.android_device_control.const import (
    EVENT_NOTIFICATION_ACKNOWLEDGED,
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
        if target == BACKUP:
            raise OSError("Backup offline")
        await recorder.send(target, body)

    manager = NotificationManager(FakeHass(), send)
    try:
        first = await manager.async_start_acknowledgement(PHONE, options())
        await advance(manager, monkeypatch, first.created_at + 61)
        assert "Could not dispatch a backup alert" in caplog.text
        assert list(manager.acknowledgements.values()) == [first]
        await advance(manager, monkeypatch, first.created_at + 121)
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
        assert sent[0]["data"]["ttl"] == 37_000
        joined = manager.acknowledgements[(BACKUP.device_id, "door")]
        assert joined.attempts_sent == 1
        assert joined.next_due == first.expires_at
    finally:
        await manager.async_shutdown()
