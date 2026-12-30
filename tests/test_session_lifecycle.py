"""Regressions for overlapping sends, cleanup, expiry, and unload."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.async_ import create_eager_task

from custom_components.android_device_control import find_phone as find_module
from custom_components.android_device_control import notifications as notify_module
from custom_components.android_device_control.const import (
    FIND_PHONE_EVENT_DEVICE_ID,
    FIND_PHONE_EVENT_SESSION_ID,
    FIND_PHONE_NOTIFICATION_ACTION_PREFIX,
    FIND_PHONE_NOTIFICATION_TAG,
)
from custom_components.android_device_control.device import AndroidTarget
from custom_components.android_device_control.find_phone import FindPhoneManager
from custom_components.android_device_control.notifications import NotificationManager
from custom_components.android_device_control.sessions import ResponseGroup

from .test_find_phone import options
from .test_notifications import FakeHass, FakeStore, Recorder, ack_options

PHONE = AndroidTarget("phone", "Pixel", "webhook-phone", "mobile_app_phone")
TABLET = AndroidTarget("tablet", "Tablet", "webhook-tablet", "mobile_app_tablet")


@pytest.fixture(params=[False, True], autouse=True)
def scheduling(request, monkeypatch):
    if request.param:
        monkeypatch.setattr(
            FakeHass,
            "async_create_background_task",
            lambda _self, coro, name: create_eager_task(coro, name=name),
        )


class Gate:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def pause(self):
        self.entered.set()
        await asyncio.wait_for(self.release.wait(), 2)

    async def wait(self):
        await asyncio.wait_for(self.entered.wait(), 2)


@pytest.fixture
async def resources():
    managers, gates = [], []
    yield managers, gates
    for gate in gates:
        gate.release.set()
    for manager in managers:
        await manager.async_shutdown()


async def test_find_phone_concurrent_replacements_leave_one_controllable_task(
    resources,
):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    calls = []

    async def send(_target, command):
        calls.append(command["message"])
        if command["message"] == "clear_notification":
            await gate.pause()

    manager = FindPhoneManager(FakeHass(), send)
    managers.append(manager)
    old = await manager.async_start(PHONE, options(stop_when_unlocked=False))
    first = asyncio.create_task(manager.async_start(PHONE, options()))
    await gate.wait()
    second = asyncio.create_task(manager.async_start(PHONE, options()))
    gate.release.set()
    one, two = await asyncio.wait_for(asyncio.gather(first, second), 2)

    assert manager.sessions == {PHONE.device_id: two}
    assert old.task.done()
    assert one.task.done()
    assert not two.task.done()
    await manager.async_stop(PHONE)
    assert all(session.task.done() for session in (old, one, two))
    assert calls[-1] == "clear_notification"


async def test_find_phone_stop_waits_for_initial_sound_before_clearing(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    calls = []

    async def send(_target, command):
        if command["message"] == "Finding phone":
            await gate.pause()
        calls.append(command["message"])

    manager = FindPhoneManager(FakeHass(), send)
    managers.append(manager)
    start = asyncio.create_task(manager.async_start(PHONE, options(wake_screen=False)))
    await gate.wait()
    stop = asyncio.create_task(manager.async_stop(PHONE))
    await asyncio.sleep(0)
    assert not stop.done()
    gate.release.set()
    session, _ = await asyncio.wait_for(asyncio.gather(start, stop), 2)
    assert calls == ["Finding phone", "clear_notification"]
    assert session.task.done()
    assert not manager.sessions


async def test_find_phone_slow_device_does_not_block_another(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)

    async def send(target, _command):
        if target == PHONE:
            await gate.pause()

    manager = FindPhoneManager(FakeHass(), send)
    managers.append(manager)
    start = asyncio.create_task(manager.async_start(PHONE, options()))
    await gate.wait()
    tablet = await asyncio.wait_for(manager.async_start(TABLET, options()), 1)
    assert manager.sessions[TABLET.device_id] is tablet
    gate.release.set()
    await start


async def test_cancelled_initial_find_phone_does_not_leave_session(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)

    async def send(_target, command):
        if command["message"] == "Finding phone":
            await gate.pause()

    manager = FindPhoneManager(FakeHass(), send)
    managers.append(manager)
    start = asyncio.create_task(manager.async_start(PHONE, options()))
    await gate.wait()
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    assert not manager.sessions


async def test_unload_during_initial_dispatch_does_not_create_repeat(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)

    async def send(_target, command):
        if command["message"] == "Finding phone":
            await gate.pause()

    manager = FindPhoneManager(FakeHass(), send)
    managers.append(manager)
    start = asyncio.create_task(manager.async_start(PHONE, options()))
    await gate.wait()
    shutdown = asyncio.create_task(manager.async_shutdown())
    await asyncio.sleep(0)
    gate.release.set()
    with pytest.raises(HomeAssistantError):
        await start
    await asyncio.wait_for(shutdown, 2)
    assert not manager.sessions
    with pytest.raises(HomeAssistantError):
        await manager.async_start(PHONE, options())


async def test_unload_during_replacement_cleanup_does_not_send_new_sound(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    calls = []

    async def send(_target, command):
        calls.append(command["message"])
        if command["message"] == "clear_notification":
            await gate.pause()

    manager = FindPhoneManager(FakeHass(), send)
    managers.append(manager)
    await manager.async_start(PHONE, options(wake_screen=False))
    start = asyncio.create_task(manager.async_start(PHONE, options(wake_screen=False)))
    await gate.wait()
    shutdown = asyncio.create_task(manager.async_shutdown())
    await asyncio.sleep(0)
    gate.release.set()
    with pytest.raises(HomeAssistantError):
        await start
    await asyncio.wait_for(shutdown, 2)
    assert calls == ["Finding phone", "clear_notification"]
    assert not manager.sessions


async def test_unload_during_prompt_send_preserves_existing_persisted_mapping(
    resources,
):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)

    async def send(_target, notification):
        if notification["message"] == "Pending":
            await gate.pause()

    store = FakeStore()
    manager = NotificationManager(FakeHass(), send, store)
    managers.append(manager)
    old = await manager.async_prompt(
        PHONE,
        title="Question",
        message="Existing",
        tag=None,
        actions=[{"id": "yes", "title": "Yes"}],
    )
    pending = asyncio.create_task(
        manager.async_prompt(
            PHONE,
            title="Question",
            message="Pending",
            tag=None,
            actions=[{"id": "yes", "title": "Yes"}],
        )
    )
    await gate.wait()
    await manager.async_shutdown()
    gate.release.set()
    with pytest.raises(HomeAssistantError):
        await pending
    assert [item["session_id"] for item in store.data["prompts"]] == [old.session_id]


async def test_stale_tablet_action_cannot_stop_phone(monkeypatch, resources):
    managers, _ = resources
    recorder = Recorder()
    manager = FindPhoneManager(FakeHass(), recorder.send)
    managers.append(manager)
    phone = await manager.async_start(PHONE, options())
    monkeypatch.setattr(find_module, "resolve_android_targets", lambda *_: [TABLET])
    recorder.calls.clear()
    await manager._async_handle_notification_action(
        SimpleNamespace(
            data={
                "action": f"{FIND_PHONE_NOTIFICATION_ACTION_PREFIX}old-tablet",
                FIND_PHONE_EVENT_DEVICE_ID: TABLET.device_id,
                FIND_PHONE_EVENT_SESSION_ID: "old-tablet",
                "tag": FIND_PHONE_NOTIFICATION_TAG,
            }
        )
    )
    assert manager.sessions == {PHONE.device_id: phone}
    assert not phone.stop_event.is_set()
    assert all(target == TABLET for target, _ in recorder.calls)


async def test_acknowledgement_stop_clear_precedes_replacement(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    calls = []

    async def send(_target, notification):
        if notification["message"] == "clear_notification":
            await gate.pause()
        calls.append(notification["message"])

    manager = NotificationManager(FakeHass(), send)
    managers.append(manager)
    await manager.async_start_acknowledgement(PHONE, ack_options(message="old"))
    stop = asyncio.create_task(manager.async_stop_acknowledgement(PHONE, "door"))
    await gate.wait()
    start = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options(message="new"))
    )
    gate.release.set()
    _, new = await asyncio.wait_for(asyncio.gather(stop, start), 2)
    assert calls == ["old", "clear_notification", "new"]
    assert manager.acknowledgements[new.key] is new


async def test_cancelled_replacement_keeps_dispatched_acknowledgement_controllable(
    resources,
):
    managers, _ = resources
    hass = FakeHass()
    recorder = Recorder()
    store = FakeStore()
    manager = NotificationManager(hass, recorder.send, store)
    managers.append(manager)
    old = await manager.async_start_acknowledgement(PHONE, ack_options(message="old"))
    start = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options(message="new"))
    )
    # Cancel the caller precisely when the old repeat task finishes retiring.
    old.task.add_done_callback(lambda _task: start.cancel())
    with pytest.raises(asyncio.CancelledError):
        await start

    new = manager.acknowledgements[old.key]
    assert new is not old
    assert not new.stop_event.is_set()
    assert not new.task.done()
    assert not manager._pending_acknowledgements
    assert store.data["acknowledgements"][0]["session_id"] == new.session_id
    await manager._async_handle_action(
        SimpleNamespace(data={"action": new.action_token})
    )
    assert not manager.acknowledgements
    assert new.task.done()
    assert hass.bus.fired[-1][1]["session_id"] == new.session_id
    assert [item["message"] for _, item in recorder.calls] == [
        "old",
        "new",
        "clear_notification",
    ]


@pytest.mark.parametrize("kind", ["find_phone", "acknowledgement"])
async def test_cancelled_stop_retires_session_metadata(resources, kind):
    managers, _ = resources
    recorder = Recorder()
    if kind == "find_phone":
        manager = FindPhoneManager(FakeHass(), recorder.send)
        session = await manager.async_start(PHONE, options())
        stop = asyncio.create_task(manager.async_stop(PHONE))
    else:
        store = FakeStore()
        manager = NotificationManager(FakeHass(), recorder.send, store)
        session = await manager.async_start_acknowledgement(PHONE, ack_options())
        stop = asyncio.create_task(manager.async_stop_acknowledgement(PHONE, "door"))
    managers.append(manager)
    session.task.add_done_callback(lambda _task: stop.cancel())
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert session.task.done()
    assert session.stop_event.is_set()
    assert recorder.calls[-1][1]["message"] == "clear_notification"
    if kind == "find_phone":
        assert not manager.sessions
        assert session.stop_complete.is_set()
    else:
        assert not manager.acknowledgements
        assert not store.data["acknowledgements"]


async def test_old_acknowledgement_click_cannot_clear_replacement(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    hass = FakeHass()
    calls = []

    async def send(_target, notification):
        if notification["message"] == "new":
            await gate.pause()
        calls.append(notification["message"])

    manager = NotificationManager(hass, send)
    managers.append(manager)
    old = await manager.async_start_acknowledgement(PHONE, ack_options(message="old"))
    start = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options(message="new"))
    )
    await gate.wait()
    action = asyncio.create_task(
        manager._async_handle_action(SimpleNamespace(data={"action": old.action_token}))
    )
    await asyncio.sleep(0)
    gate.release.set()
    new, _ = await asyncio.wait_for(asyncio.gather(start, action), 2)
    assert calls == ["old", "new"]
    assert [data["reason"] for _, data in hass.bus.fired] == ["replaced"]
    assert manager.acknowledgements[new.key] is new


@pytest.mark.parametrize("replacement_fails", [False, True])
async def test_acknowledgement_during_initial_send_is_not_lost(
    resources, replacement_fails
):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    hass = FakeHass()
    calls = []

    async def send(_target, notification):
        if notification["message"] == "new":
            await gate.pause()
            if replacement_fails:
                raise RuntimeError("replacement failed")
        calls.append(notification["message"])

    manager = NotificationManager(hass, send)
    managers.append(manager)
    old = await manager.async_start_acknowledgement(PHONE, ack_options(message="old"))
    start = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options(message="new"))
    )
    await gate.wait()
    pending = next(iter(manager._pending_acknowledgements.values()))
    action = asyncio.create_task(
        manager._async_handle_action(
            SimpleNamespace(data={"action": pending.action_token})
        )
    )
    await asyncio.sleep(0)
    gate.release.set()
    if replacement_fails:
        with pytest.raises(RuntimeError, match="replacement failed"):
            await start
        await action
        assert manager.acknowledgements[old.key] is old
        assert not old.task.done()
        assert not hass.bus.fired
        assert calls == ["old"]
    else:
        new, _ = await asyncio.wait_for(asyncio.gather(start, action), 2)
        assert not manager.acknowledgements
        assert new.task.done()
        assert hass.bus.fired[-1][1]["session_id"] == new.session_id
        assert calls == ["old", "new", "clear_notification"]
    assert not manager._pending_acknowledgements


async def test_expired_old_acknowledgement_cannot_clear_new_owner(resources):
    managers, _ = resources
    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send)
    managers.append(manager)
    old = await manager.async_start_acknowledgement(PHONE, ack_options(message="old"))
    new = await manager.async_start_acknowledgement(PHONE, ack_options(message="new"))
    assert not await manager._async_stop_acknowledgement(old, clear=True)
    assert [item["message"] for _, item in recorder.calls] == ["old", "new"]
    assert manager.acknowledgements[new.key] is new


async def test_acknowledgement_slow_target_does_not_block_another(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)

    async def send(target, _notification):
        if target == PHONE:
            await gate.pause()

    manager = NotificationManager(FakeHass(), send)
    managers.append(manager)
    start = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options())
    )
    await gate.wait()
    await asyncio.wait_for(
        manager.async_start_acknowledgement(TABLET, ack_options()), 1
    )
    gate.release.set()
    await start


@pytest.mark.parametrize("expired", [False, True])
async def test_prompt_lifetime_during_uptime(monkeypatch, resources, expired):
    managers, _ = resources
    hass = FakeHass()
    store = FakeStore()
    manager = NotificationManager(hass, Recorder().send, store)
    managers.append(manager)
    prompt = await manager.async_prompt(
        PHONE,
        title="Question",
        message="Continue?",
        tag=None,
        actions=[{"id": "yes", "title": "Yes"}],
    )
    monkeypatch.setattr(
        notify_module.time,
        "time",
        lambda: prompt.created_at + notify_module.SESSION_TTL + (1 if expired else -1),
    )
    await manager._async_handle_action(
        SimpleNamespace(data={"action": next(iter(prompt.actions_by_token))})
    )
    assert bool(hass.bus.fired) is not expired
    assert not store.data["prompts"]


async def test_restored_acknowledgement_expires_during_uptime(monkeypatch, resources):
    managers, _ = resources
    hass, store = FakeHass(), FakeStore()
    first = NotificationManager(hass, Recorder().send, store)
    managers.append(first)
    old = await first.async_start_acknowledgement(PHONE, ack_options())
    await first.async_shutdown()
    restarted = NotificationManager(hass, Recorder().send, store)
    managers.append(restarted)
    await restarted._async_ensure_loaded()
    assert hass.bus.fired[-1][1]["reason"] == "restart"
    hass.bus.fired.clear()
    monkeypatch.setattr(
        notify_module.time,
        "time",
        lambda: old.created_at + notify_module.SESSION_TTL + 1,
    )
    await restarted._async_handle_action(
        SimpleNamespace(data={"action": old.action_token})
    )
    assert not hass.bus.fired
    assert not store.data["acknowledgements"]


async def test_unload_cancels_restore_and_rejects_queued_first_send(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    recorder = Recorder()

    class SlowStore(FakeStore):
        async def async_load(self):
            await gate.pause()
            return await super().async_load()

    manager = NotificationManager(FakeHass(), recorder.send, SlowStore())
    managers.append(manager)
    manager.async_register()
    await gate.wait()
    start = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options())
    )
    await asyncio.sleep(0)
    await asyncio.wait_for(manager.async_shutdown(), 1)
    with pytest.raises(HomeAssistantError):
        await start
    assert not recorder.calls
    assert not manager.acknowledgements


async def _question(manager, target, **kwargs):
    return await manager.async_prompt(
        target,
        title="Door",
        message="Open it?",
        actions=[{"id": "answer", "title": "Answer"}],
        tag=kwargs.pop("tag", None),
        **kwargs,
    )


def _reply(session, text="yes"):
    return SimpleNamespace(
        data={
            "action": next(iter(session.actions_by_token)),
            "webhook_id": session.target.webhook_id,
            "reply_text": text,
        }
    )


async def test_group_questions_have_one_winner_across_reload(resources):
    managers, _ = resources
    store, recorder = FakeStore(), Recorder()
    manager = NotificationManager(FakeHass(), recorder.send, store)
    managers.append(manager)
    group = ResponseGroup()
    phone = await _question(manager, PHONE, group=group)
    tablet = await _question(manager, TABLET, group=group)
    await manager.async_shutdown()
    restarted = NotificationManager(FakeHass(), recorder.send, store)
    managers.append(restarted)
    await asyncio.gather(
        *(
            restarted._async_handle_action(_reply(item))
            for item in (phone, tablet, phone)
        )
    )
    (event,) = restarted.hass.bus.fired
    assert event[1]["group_id"] == group.group_id
    assert event[1]["session_id"] in (phone.session_id, tablet.session_id)
    assert not restarted.prompts
    assert not store.data["prompts"]
    assert {
        body["data"]["tag"]
        for _, body in recorder.calls
        if body["message"] == "clear_notification"
    } == {phone.display_tag, tablet.display_tag}


async def test_group_winner_clears_a_slow_sibling_after_dispatch(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    recorder = Recorder()

    async def send(target, body):
        if target is TABLET and "actions" in body["data"]:
            await gate.pause()
        await recorder.send(target, body)

    manager = NotificationManager(FakeHass(), send)
    managers.append(manager)
    group = ResponseGroup()
    phone = await _question(manager, PHONE, group=group)
    slow = asyncio.create_task(_question(manager, TABLET, group=group))
    await gate.wait()
    await manager._async_handle_action(_reply(phone))
    gate.release.set()
    tablet = await slow
    await manager._async_handle_action(_reply(tablet))
    assert len(manager.hass.bus.fired) == 1
    assert not manager.prompts
    assert [body["message"] for target, body in recorder.calls if target is TABLET] == [
        "Open it?",
        "clear_notification",
    ]


async def test_delayed_reply_clear_cannot_erase_a_reused_tag(resources, monkeypatch):
    managers, _ = resources
    recorder = Recorder()
    manager = NotificationManager(FakeHass(), recorder.send)
    managers.append(manager)
    monkeypatch.setattr(notify_module, "REPLY_CLEAR_DELAY", 0.02)
    question = await _question(manager, PHONE, tag="door", text_input=True)
    closing = asyncio.create_task(manager._async_handle_action(_reply(question)))
    await asyncio.sleep(0)
    assert question.closed
    await manager.async_send_notification(
        PHONE, {"message": "New", "data": {"tag": "door"}}
    )
    await closing
    assert [body["message"] for _, body in recorder.calls] == ["Open it?", "New"]


async def test_multiple_inline_replies_are_deliberate_and_survive_reload(resources):
    managers, _ = resources
    store, recorder = FakeStore(), Recorder()
    manager = NotificationManager(FakeHass(), recorder.send, store)
    managers.append(manager)
    question = await _question(manager, PHONE, text_input=True, multiple=True)
    await manager._async_handle_action(_reply(question, "one"))
    assert manager.hass.bus.fired[0][1]["response_text"] == "one"
    await manager.async_shutdown()
    restored = NotificationManager(FakeHass(), recorder.send, store)
    managers.append(restored)
    await restored._async_handle_action(_reply(question, "two"))
    assert restored.hass.bus.fired[0][1]["response_text"] == "two"
    assert len(recorder.calls) == 1
    assert question.session_id in restored.prompts


async def test_pending_alert_reserves_capacity_until_cancelled(resources, monkeypatch):
    monkeypatch.setattr(notify_module, "MAX_PERSISTED_ACKNOWLEDGEMENTS", 1)
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    recorder = Recorder()

    async def send(target, body):
        if target == PHONE:
            await gate.pause()
        await recorder.send(target, body)

    manager = NotificationManager(FakeHass(), send, FakeStore())
    managers.append(manager)
    first = asyncio.create_task(
        manager.async_start_acknowledgement(PHONE, ack_options())
    )
    await gate.wait()
    try:
        with pytest.raises(HomeAssistantError, match="active alerts"):
            await manager.async_start_acknowledgement(TABLET, ack_options())
        assert not recorder.calls
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    await manager.async_start_acknowledgement(TABLET, ack_options())
    assert len(recorder.calls) == 1


@pytest.mark.parametrize("reload", [False, True])
async def test_delayed_alert_stop_preserves_new_question(resources, reload):
    managers, _ = resources
    recorder, store = Recorder(), FakeStore()
    hass = FakeHass()
    manager = NotificationManager(hass, recorder.send, store)
    managers.append(manager)
    await manager.async_start_acknowledgement(PHONE, ack_options(tag="door"))
    question = await _question(manager, PHONE, tag="door")
    assert not manager.acknowledgements
    if reload:
        await manager.async_shutdown()
        manager = NotificationManager(hass, recorder.send, store)
        managers.append(manager)
    recorder.calls.clear()
    assert not await manager.async_stop_acknowledgement(PHONE, "door")
    assert not recorder.calls
    await manager._async_handle_action(_reply(question))
    assert hass.bus.fired[-1][1]["session_id"] == question.session_id
    assert not await manager.async_stop_acknowledgement(TABLET, "door")
    assert recorder.calls[-1][0] == TABLET
    assert recorder.calls[-1][1]["message"] == "clear_notification"


@pytest.mark.parametrize("kind", ["prompt", "alert", "resume"])
async def test_restart_after_push_before_notify_returns(resources, kind):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    hass, store, recorder = FakeHass(), FakeStore(), Recorder()

    async def hold(target, body):
        await recorder.send(target, body)
        await gate.pause()

    manager = NotificationManager(hass, hold, store)
    managers.append(manager)
    await manager._async_ensure_loaded()
    start = asyncio.create_task(
        _question(manager, PHONE, tag="door")
        if kind == "prompt"
        else manager.async_start_acknowledgement(
            PHONE, ack_options(resume_after_restart=kind == "resume")
        )
    )
    await gate.wait()
    token = recorder.calls[0][1]["data"]["actions"][0]["action"]
    snapshot = json.dumps(store.data)
    assert token in snapshot
    assert ("Check the door" in snapshot) is (kind == "resume")
    recovered = NotificationManager(
        hass, recorder.send, FakeStore(json.loads(snapshot))
    )
    managers.append(recovered)
    await recovered._async_ensure_loaded()
    assert bool(recovered.acknowledgements) is (kind == "resume")
    assert len(recorder.calls) == 1
    action = SimpleNamespace(data={"action": token, "webhook_id": PHONE.webhook_id})
    await recovered._async_handle_action(action)
    await recovered._async_handle_action(action)
    gate.release.set()
    original = await start
    responses = [data for name, data in hass.bus.fired if not name.endswith("_expired")]
    assert [data["session_id"] for data in responses] == [original.session_id]
    assert not recovered.acknowledgements
    assert not recovered.stale_acknowledgements
    assert not recovered.prompts


async def test_ack_event_and_persisted_retirement_precede_both_clears(resources):
    managers, gates = resources
    gate = Gate()
    gates.append(gate)
    hass, store, clearing = FakeHass(), FakeStore(), []

    async def slow_clear(target, body):
        if body["message"] == "clear_notification":
            assert not store.data["acknowledgements"]
            assert len(hass.bus.fired) == 1
            clearing.append(target.device_id)
            if len(clearing) == 2:
                gate.entered.set()
            await asyncio.wait_for(gate.release.wait(), 2)

    manager = NotificationManager(hass, slow_clear, store)
    managers.append(manager)
    opts = ack_options(group=ResponseGroup(), resume_after_restart=True)
    winner = await manager.async_start_acknowledgement(PHONE, opts)
    await manager.async_start_acknowledgement(TABLET, opts)
    clicking = asyncio.create_task(
        manager._async_handle_action(
            SimpleNamespace(data={"action": winner.action_token})
        )
    )
    await gate.wait()
    assert sorted(clearing) == ["phone", "tablet"]
    assert hass.bus.fired[0][1]["session_id"] == winner.session_id
    gate.release.set()
    await clicking


@pytest.mark.parametrize("kind", ["prompt", "alert"])
async def test_known_dispatch_failure_rolls_back_persisted_replacement(resources, kind):
    managers, _ = resources
    store, hass = FakeStore(), FakeHass()
    sends = 0

    async def fail_second(_target, _body):
        nonlocal sends
        sends += 1
        if sends == 2:
            raise OSError("offline")

    manager = NotificationManager(hass, fail_second, store)
    managers.append(manager)
    old = await manager.async_start_acknowledgement(
        PHONE, ack_options(resume_after_restart=True)
    )
    replacement = (
        manager.async_start_acknowledgement(PHONE, ack_options())
        if kind == "alert"
        else _question(manager, PHONE, tag="door")
    )
    with pytest.raises(OSError, match="offline"):
        await replacement
    assert not store.data.get("pending_prompts")
    assert [record["session_id"] for record in store.data["acknowledgements"]] == [
        old.session_id
    ]
    assert manager.acknowledgements[old.key] is old


@pytest.mark.parametrize("existing", [False, True])
async def test_cancelled_send_keeps_one_usable_owner_across_restart(
    resources, existing
):
    managers, gates = resources
    store, hass, recorder = FakeStore(), FakeHass(), Recorder()
    gate = Gate()
    gates.append(gate)

    async def send(target, body):
        await recorder.send(target, body)
        if body["message"] == "new":
            await gate.pause()

    manager = NotificationManager(hass, send, store)
    managers.append(manager)
    if existing:
        await manager.async_start_acknowledgement(PHONE, ack_options(message="old"))
    task = asyncio.create_task(
        manager.async_start_acknowledgement(
            PHONE, ack_options(message="new", resume_after_restart=True)
        )
    )
    await gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager._pending_acknowledgements
    assert len(store.data["acknowledgements"]) == 1
    assert "new" not in json.dumps(store.data)
    await manager.async_shutdown()
    restored = NotificationManager(hass, recorder.send, store)
    managers.append(restored)
    await restored._async_ensure_loaded()
    assert not restored.acknowledgements
    token = recorder.calls[0][1]["data"]["actions"][0]["action"]
    await restored._async_handle_action(SimpleNamespace(data={"action": token}))
    assert not restored.stale_acknowledgements
    assert recorder.calls[-1][1]["message"] == "clear_notification"
