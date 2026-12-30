"""Exercise restart, expiration, escalation and multi-device alert ownership."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.android_device_control import notifications
from custom_components.android_device_control.const import (
    EVENT_NOTIFICATION_ACKNOWLEDGED,
    EVENT_NOTIFICATION_EXPIRED,
    EVENT_NOTIFICATION_SNOOZED,
)
from custom_components.android_device_control.notifications import NotificationManager
from custom_components.android_device_control.sessions import ResponseGroup

from .test_notifications import (
    FakeHass,
    FakeStore,
    Recorder,
    ack_options,
    instant_timeout,
)
from .test_session_lifecycle import PHONE, TABLET


def test_diagnostics_before_initial_store_load():
    manager = NotificationManager(FakeHass(), Recorder().send, FakeStore())
    report = manager.diagnostics()
    assert report["store_loaded"] is False
    assert report["last_save_failed"] is False


def answer(session):
    return SimpleNamespace(data={"action": session.action_token})


@pytest.mark.parametrize("clear", [False, True])
async def test_expiry_is_terminal_but_retained_buttons_work(monkeypatch, clear):
    monkeypatch.setattr(notifications.asyncio, "wait_for", instant_timeout)
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    session = await manager.async_start_acknowledgement(
        PHONE,
        ack_options(
            max_attempts=2,
            clear_on_expiry=clear,
            escalation_channel="Loud",
            escalation_speech=True,
            resume_after_restart=True,
        ),
    )
    await session.task
    messages = [body["message"] for _, body in recorder.calls]
    assert messages == ["Check the door", "Check the door", "TTS"] + (
        ["clear_notification"] if clear else []
    )
    assert recorder.calls[0][1]["data"]["channel"] == "Important"
    assert recorder.calls[1][1]["data"]["channel"] == "Loud"
    assert recorder.calls[2][1]["data"]["media_stream"] == "alarm_stream_max"
    assert "Check the door" not in json.dumps(store.data)
    assert hass.bus.fired == [
        (
            EVENT_NOTIFICATION_EXPIRED,
            {
                "reason": "attempts_exhausted",
                "device_id": "phone",
                "attempts": 2,
                "session_id": session.session_id,
                "tag": "door",
            },
        )
    ]
    await manager._async_handle_action(answer(session))
    await manager._async_handle_action(answer(session))
    assert len(hass.bus.fired) == (1 if clear else 2)
    if not clear:
        assert hass.bus.fired[-1][0] == EVENT_NOTIFICATION_ACKNOWLEDGED
    assert recorder.calls[-1][1]["message"] == "clear_notification"
    assert not store.data["acknowledgements"]
    await manager.async_shutdown()


async def test_metadata_only_reload_and_reuse_never_clear_new_owner():
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    alert = await manager.async_start_acknowledgement(PHONE, ack_options())
    assert alert.options.message not in json.dumps(store.data)
    await manager.async_shutdown()
    for _ in range(2):
        manager = NotificationManager(hass, recorder.send, store)
        await manager._async_ensure_loaded()
        assert alert.action_token in manager.stale_acknowledgements
        await manager.async_shutdown()
    assert [name for name, _ in hass.bus.fired] == [EVENT_NOTIFICATION_EXPIRED]
    manager = NotificationManager(hass, recorder.send, store)
    await manager.async_send_notification(
        PHONE, {"message": "Replacement", "data": {"tag": "door"}}
    )
    await manager._async_handle_action(answer(alert))
    assert [call["message"] for _, call in recorder.calls] == [
        "Check the door",
        "Replacement",
    ]
    assert not store.data["acknowledgements"]
    await manager.async_shutdown()


@pytest.mark.parametrize("elapsed", [1, 130, 360])
async def test_restart_skips_missed_intervals_and_keeps_deadline(monkeypatch, elapsed):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    first = NotificationManager(hass, recorder.send, store)
    session = await first.async_start_acknowledgement(
        PHONE,
        ack_options(repeat_interval=60, max_attempts=5, resume_after_restart=True),
    )
    await first.async_shutdown()
    assert session.options.message in json.dumps(store.data)
    monkeypatch.setattr(
        notifications.time, "time", lambda: session.created_at + elapsed
    )
    restarted = NotificationManager(hass, recorder.send, store)
    try:
        await restarted._async_ensure_loaded()
        for _ in range(6):
            await asyncio.sleep(0)
        if elapsed >= 300:
            assert hass.bus.fired[0][1]["reason"] == "deadline_reached"
            assert len(recorder.calls) == 1
            assert not restarted.acknowledgements
        else:
            current = restarted.acknowledgements[session.key]
            assert current.session_id == session.session_id
            assert current.action_token == session.action_token
            assert current.next_slot == (3 if elapsed >= 120 else 1)
            assert len(recorder.calls) == (2 if elapsed >= 120 else 1)
            assert not hass.bus.fired
            await restarted._async_handle_action(answer(session))
            assert not store.data["acknowledgements"]
    finally:
        await restarted.async_shutdown()


@pytest.mark.parametrize("reload", [False, True])
async def test_first_acknowledgement_wins_across_devices(reload):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    options = ack_options(group=ResponseGroup(), resume_after_restart=True)
    sessions = await asyncio.gather(
        *(manager.async_start_acknowledgement(t, options) for t in (PHONE, TABLET))
    )
    if reload:
        await manager.async_shutdown()
        manager = NotificationManager(hass, recorder.send, store)
        await manager._async_ensure_loaded()
    try:
        await asyncio.gather(
            *(manager._async_handle_action(answer(s)) for s in sessions)
        )
        assert not manager.acknowledgements
        assert not store.data["acknowledgements"]
        assert [name for name, _ in hass.bus.fired] == [EVENT_NOTIFICATION_ACKNOWLEDGED]
        assert hass.bus.fired[0][1]["group_id"] == options.group.group_id
        assert {
            t for t, body in recorder.calls if body["message"] == "clear_notification"
        } == {PHONE, TABLET}
    finally:
        await manager.async_shutdown()


async def test_bad_resume_schedule_cannot_start_tasks():
    store = FakeStore()
    manager = NotificationManager(FakeHass(), Recorder().send, store)
    await manager.async_start_acknowledgement(
        PHONE, ack_options(resume_after_restart=True)
    )
    await manager.async_shutdown()
    store.data["acknowledgements"][0]["resume"]["repeat_interval"] = 0
    restored = NotificationManager(FakeHass(), Recorder().send, store)
    await restored._async_ensure_loaded()
    assert not restored.acknowledgements
    assert not store.data["acknowledgements"]
    await restored.async_shutdown()


async def test_accepted_resumable_alerts_survive_at_capacity():
    store, recorder = FakeStore(), Recorder()
    manager = NotificationManager(FakeHass(), recorder.send, store)
    limit = notifications.MAX_PERSISTED_ACKNOWLEDGEMENTS
    try:
        for i in range(limit):
            await manager.async_start_acknowledgement(
                PHONE, ack_options(tag=str(i), resume_after_restart=True)
            )
        with pytest.raises(HomeAssistantError, match="active alerts"):
            await manager.async_start_acknowledgement(PHONE, ack_options(tag="extra"))
        assert len(recorder.calls) == limit
        await manager.async_start_acknowledgement(
            PHONE, ack_options(tag="0", resume_after_restart=True)
        )
        accepted = {s.session_id for s in manager.acknowledgements.values()}
        assert len(accepted) == limit
    finally:
        await manager.async_shutdown()
    restored = NotificationManager(FakeHass(), recorder.send, store)
    try:
        await restored._async_ensure_loaded()
        assert {s.session_id for s in restored.acknowledgements.values()} == accepted
    finally:
        await restored.async_shutdown()


async def test_startup_retries_without_another_service_call():
    class UnavailableStore(FakeStore):
        async def async_load(self):
            if not self.ready:
                self.ready = True
                raise OSError("temporarily unavailable")
            return await super().async_load()

    store = UnavailableStore()
    store.ready = True
    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send, store)
    alert = await manager.async_start_acknowledgement(
        PHONE, ack_options(resume_after_restart=True)
    )
    await manager.async_shutdown()
    store.ready = False
    restored = NotificationManager(FakeHass(), recorder.send, store)
    restored.async_register()
    try:
        await asyncio.wait_for(restored._restore_task, timeout=5)
        assert restored.acknowledgements[alert.key].session_id == alert.session_id
        assert len(recorder.calls) == 1
    finally:
        await restored.async_shutdown()


async def test_saved_command_text_is_interrupted_without_replay():
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    alert = await manager.async_start_acknowledgement(
        PHONE, ack_options(resume_after_restart=True)
    )
    await manager.async_shutdown()
    store.data["acknowledgements"][0]["resume"]["message"] = "remove_channel"
    recorder.calls.clear()
    restored = NotificationManager(hass, recorder.send, store)
    try:
        await restored._async_ensure_loaded()
        assert not restored.acknowledgements
        assert not recorder.calls
        assert "resume" not in store.data["acknowledgements"][0]
        assert [event for event, _ in hass.bus.fired] == [EVENT_NOTIFICATION_EXPIRED]
        assert hass.bus.fired[0][1]["reason"] == "restart"
        await restored._async_handle_action(answer(alert))
        assert hass.bus.fired[-1][0] == EVENT_NOTIFICATION_ACKNOWLEDGED
        assert [body["message"] for _, body in recorder.calls] == ["clear_notification"]
    finally:
        await restored.async_shutdown()


@pytest.mark.parametrize("confirm", [False, True])
async def test_unreadable_store_preserves_urgent_display_and_old_owner(confirm):
    class BrokenStore(FakeStore):
        async def async_load(self):
            raise OSError("Temporary read failure")

    store, recorder = BrokenStore({"keep": True}), Recorder()
    manager = NotificationManager(FakeHass(), recorder.send, store)
    body = {"message": "Leak", "data": {"tag": "door", "confirmation": confirm}}
    try:
        result = await manager.async_deliver_display(PHONE, body, urgent=True)
        assert not result["session_tracking"]
        assert result["tag"] != "door"
        assert recorder.calls == [
            (PHONE, {"message": "Leak", "data": {"tag": result["tag"]}})
        ]
        assert body["data"]["tag"] == "door"
        with pytest.raises(HomeAssistantError, match="Cannot read"):
            await manager.async_deliver_display(PHONE, body, urgent=False)
        assert store.data == {"keep": True}
        assert len(recorder.calls) == 1
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("restart", [False, True])
async def test_snooze_defers_one_attempt_and_survives_reload(monkeypatch, restart):
    hass, store, recorder = FakeHass(), FakeStore(), Recorder()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        session = await manager.async_start_acknowledgement(
            PHONE,
            ack_options(
                max_attempts=2,
                repeat_interval=60,
                snooze_duration=600,
                resume_after_restart=True,
            ),
        )
        actions = recorder.calls[0][1]["data"]["actions"]
        assert [action["title"] for action in actions] == [
            "Got it",
            "Remind me in 10 min",
        ]
        snooze = actions[1]["action"]
        now = session.created_at + 5
        monkeypatch.setattr(notifications.time, "time", lambda: now)
        await manager._async_handle_action(
            SimpleNamespace(data={"action": snooze, "webhook_id": "wrong"})
        )
        assert not session.snoozed
        event = SimpleNamespace(data={"action": snooze, "webhook_id": PHONE.webhook_id})
        await asyncio.gather(
            manager._async_handle_action(event), manager._async_handle_action(event)
        )
        assert [name for name, _ in hass.bus.fired] == [EVENT_NOTIFICATION_SNOOZED]
        assert session.snoozed
        assert session.next_due == pytest.approx(now + 600, abs=0.01, rel=0)
        assert session.attempts_sent == 1
        assert recorder.calls[-1][1]["message"] == "clear_notification"
        assert 0 < recorder.calls[-1][1]["data"]["ttl"] < 600_000
        if restart:
            await manager.async_shutdown()
            manager = NotificationManager(hass, recorder.send, store)
            await manager._async_ensure_loaded()
            session = manager.acknowledgements[session.key]
            assert session.snoozed
            await manager._async_handle_action(event)
        assert len(recorder.calls) == 2
        now += 601
        session.rescheduled.set()
        for _ in range(10):
            await asyncio.sleep(0)
            if session.attempts_sent == 2:
                break
        assert not session.snoozed
        assert session.attempts_sent == 2
        assert recorder.calls[-1][1]["data"]["actions"] == actions[:1]
        await manager._async_handle_action(event)
        assert not session.snoozed
        await manager._async_handle_action(answer(session))
        assert [name for name, _ in hass.bus.fired] == [
            EVENT_NOTIFICATION_SNOOZED,
            EVENT_NOTIFICATION_ACKNOWLEDGED,
        ]
    finally:
        await manager.async_shutdown()


async def test_snooze_is_local_and_acknowledgement_still_wins():
    hass, recorder = FakeHass(), Recorder()
    manager = NotificationManager(hass, recorder.send)
    opts = ack_options(group=ResponseGroup(), snooze_duration=300, snooze_label="Later")
    try:
        primary = await manager.async_start_acknowledgement(PHONE, opts)
        sibling = await manager.async_start_acknowledgement(TABLET, opts)
        later = recorder.calls[0][1]["data"]["actions"][1]
        assert later["title"] == "Later"
        await manager._async_handle_action(SimpleNamespace(data=later))
        assert primary.snoozed
        assert not sibling.snoozed
        assert not opts.group.winner
        await manager._async_handle_action(answer(sibling))
        assert not manager.acknowledgements
        assert opts.group.winner == sibling.session_id
    finally:
        await manager.async_shutdown()


async def test_last_reminder_before_token_expiry_survives_reload(monkeypatch):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        session = await manager.async_start_acknowledgement(
            PHONE,
            ack_options(
                max_attempts=20,
                repeat_interval=3600,
                snooze_duration=3600,
                resume_after_restart=True,
            ),
        )
        now = session.created_at
        monkeypatch.setattr(notifications.time, "time", lambda: now)
        for _ in range(12):
            now += 3599
            await manager._async_handle_action(
                SimpleNamespace(
                    data={"action": session.snooze_action(session.next_slot)}
                )
            )
            now += 3600
            session.rescheduled.set()
            for _ in range(10):
                await asyncio.sleep(0)
                if not session.snoozed:
                    break
            assert not session.snoozed
        assert session.next_due > session.expires_at
        assert session.expires_at == now + 12
        assert recorder.calls[-1][1]["data"]["ttl"] == 12_000
        await manager.async_shutdown()
        manager = NotificationManager(hass, recorder.send, store)
        await manager._async_ensure_loaded()
        assert manager.acknowledgements[session.key].expires_at == now + 12
        await manager._async_handle_action(answer(session))
        assert hass.bus.fired[-1][0] == EVENT_NOTIFICATION_ACKNOWLEDGED
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize(
    ("window", "clear", "last_ttl"),
    [(3600, False, 3_600_000), (3600, True, 50_000), (86400, False, 86_330_000)],
)
async def test_custom_queue_window_survives_reload_and_respects_button_lifetime(
    monkeypatch, window, clear, last_ttl
):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    now = notifications.time.time()
    monkeypatch.setattr(notifications.time, "time", lambda: now)
    try:
        await manager.async_start_acknowledgement(
            PHONE,
            ack_options(
                max_attempts=2,
                repeat_interval=60,
                expires_after=window,
                clear_on_expiry=clear,
                resume_after_restart=True,
            ),
        )
        assert recorder.calls[-1][1]["data"]["ttl"] == 60_000
        await manager.async_shutdown()
        now += 70
        manager = NotificationManager(hass, recorder.send, store)
        await manager._async_ensure_loaded()
        for _ in range(10):
            await asyncio.sleep(0)
            if len(recorder.calls) == 2:
                break
        assert recorder.calls[-1][1]["data"]["ttl"] == last_ttl
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("final", [False, True])
async def test_older_snooze_survives_missed_push_and_default_restart(
    monkeypatch, restart, final
):
    hass, recorder, store = FakeHass(), Recorder(), FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    try:
        session = await manager.async_start_acknowledgement(
            PHONE,
            ack_options(
                snooze_duration=120, repeat_interval=60, max_attempts=2 if final else 3
            ),
        )
        event = SimpleNamespace(data=recorder.calls[0][1]["data"]["actions"][1])
        now = session.created_at + 61
        monkeypatch.setattr(notifications.time, "time", lambda: now)
        session.rescheduled.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert session.attempts_sent == 2
        await manager._async_handle_action(event)
        assert session.snoozed
        assert "Check the door" not in json.dumps(store.data)
        if restart:
            await manager.async_shutdown()
            now += 300
            manager = NotificationManager(hass, recorder.send, store)
            await manager._async_ensure_loaded()
            session = manager.acknowledgements[session.key]
        else:
            now += 121
            session.rescheduled.set()
        for _ in range(12):
            await asyncio.sleep(0)
        assert session.attempts_sent == 3
        assert recorder.calls[-1][1]["message"] == (
            "An alert you snoozed needs attention." if restart else "Check the door"
        )
        await manager._async_handle_action(event)
        assert not session.snoozed
        assert len(recorder.calls) == 4
    finally:
        await manager.async_shutdown()
