"""Exercise real Home Assistant services, background work, and storage."""

import asyncio
import json
from types import MappingProxyType, SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script
from homeassistant.helpers.storage import Store

from custom_components.android_device_control import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
    audio,
)
from custom_components.android_device_control import services as services_module
from custom_components.android_device_control.const import (
    DATA_FIND_PHONE_MANAGER,
    DATA_NOTIFICATION_MANAGER,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    EVENT_MOBILE_APP_NOTIFICATION_RECEIVED,
    EVENT_NOTIFICATION_ACKNOWLEDGED,
    EVENT_NOTIFICATION_ACTION,
)
from custom_components.android_device_control.device import AndroidTarget
from custom_components.android_device_control.notifications import (
    STORE_KEY,
    NotificationManager,
)
from custom_components.android_device_control.services import async_unregister_services

from .mobile_app import register_routes
from .test_notifications import Recorder, ack_options

PHONE = AndroidTarget("phone", "Pixel", "webhook-phone", "mobile_app_phone")


async def test_stop_event_retires_listeners_without_double_unsubscribe(server, caplog):
    hass, calls = server
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await manager._async_ensure_loaded()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await asyncio.wait_for(hass.async_block_till_done(), 1)
    assert "Unable to remove unknown job listener" not in caplog.text
    assert EVENT_HOMEASSISTANT_STOP not in hass.bus.async_listeners()
    assert not calls


async def test_unload_closes_notifications_while_find_phone_dispatch_drains(server):
    hass, calls = server
    config_entry = entry()
    await async_setup_entry(hass, config_entry)
    notifications = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await notifications._async_ensure_loaded()
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_find(call):
        calls.append(call)
        if call.data["message"] == "Finding phone":
            entered.set()
            await release.wait()

    hass.services.async_register("notify", PHONE.notify_service, slow_find)
    start = asyncio.create_task(
        hass.services.async_call(
            DOMAIN,
            "find_phone",
            {"device_id": "phone", "wake_screen": False, "stop_when_unlocked": False},
            blocking=True,
        )
    )
    await asyncio.wait_for(entered.wait(), 1)
    unload = asyncio.create_task(async_unload_entry(hass, config_entry))
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        assert not hass.services.has_service(DOMAIN, "find_phone")
        assert not unload.done()
        # An already queued action holds this manager reference. It must not
        # dispatch while unload is waiting for the other manager's transport.
        with pytest.raises(HomeAssistantError) as raised:
            await notifications.async_prompt(
                PHONE,
                title="Late prompt",
                message="Must not dispatch",
                tag=None,
                actions=[{"id": "yes", "title": "Yes"}],
            )
        assert raised.value.translation_key == "integration_unloading"
        assert [call.data["message"] for call in calls] == ["Finding phone"]
    finally:
        release.set()
        await asyncio.gather(start, unload, return_exceptions=True)
    assert DOMAIN not in hass.data


def entry():
    return ConfigEntry(
        data={},
        options={},
        domain=DOMAIN,
        source="user",
        title="Android",
        unique_id=DOMAIN,
        version=1,
        minor_version=1,
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
    )


@pytest.fixture
async def server(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    register_routes(hass, PHONE)
    calls = []

    async def notify(call):
        calls.append(call)

    hass.services.async_register("notify", PHONE.notify_service, notify)
    monkeypatch.setattr(
        "custom_components.android_device_control.services.resolve_android_targets",
        lambda *_: [PHONE],
    )
    yield hass, calls
    await async_unregister_services(hass)
    await hass.async_block_till_done()
    hass.import_executor.shutdown(wait=False)


async def test_entry_background_tasks_do_not_block_idle_and_unload_cancels(server):
    hass, calls = server
    config_entry = entry()
    assert await async_setup_entry(hass, config_entry)
    notifications = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await notifications._async_ensure_loaded()
    context = Context(user_id="initiating-user")
    await hass.services.async_call(
        DOMAIN,
        "find_phone",
        {"device_id": "phone", "stop_when_unlocked": False, "wake_screen": False},
        blocking=True,
        context=context,
    )
    await hass.services.async_call(
        DOMAIN,
        "notify_until_acknowledged",
        {"device_id": "phone", "title": "Door", "message": "Check it"},
        blocking=True,
        context=context,
    )
    find = hass.data[DOMAIN][DATA_FIND_PHONE_MANAGER].sessions["phone"]
    acknowledgement = next(iter(notifications.acknowledgements.values()))
    assert find.task in config_entry._background_tasks
    assert acknowledgement.task in config_entry._background_tasks
    await asyncio.wait_for(hass.async_block_till_done(), 1)
    assert all(call.context is context for call in calls)
    assert all(call.data["target"] == [PHONE.webhook_id] for call in calls)

    assert await async_unload_entry(hass, config_entry)
    assert find.task.cancelled()
    assert acknowledgement.task.cancelled()
    assert not hass.services.has_service(DOMAIN, "find_phone")
    assert DOMAIN not in hass.data
    listeners = hass.bus.async_listeners()
    assert EVENT_MOBILE_APP_NOTIFICATION_ACTION not in listeners
    assert EVENT_MOBILE_APP_NOTIFICATION_RECEIVED not in listeners


async def test_real_service_validation_rejects_before_dispatch(server):
    hass, calls = server
    config_entry = entry()
    await async_setup_entry(hass, config_entry)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "set_screen_brightness",
            {"device_id": "phone", "brightness": 101},
            blocking=True,
        )
    assert not calls


async def test_repeat_retains_initiating_context_after_service_returns(server):
    hass, calls = server
    await async_setup_entry(hass, entry())
    context = Context(user_id="repeat-initiator")
    await hass.services.async_call(
        DOMAIN,
        "find_phone",
        {
            "device_id": "phone",
            "stop_when_unlocked": False,
            "wake_screen": False,
            "repeat_interval": {"seconds": 3},
            "max_attempts": 2,
        },
        blocking=True,
        context=context,
    )
    repeated = asyncio.Event()

    async def capture(call):
        calls.append(call)
        repeated.set()

    hass.services.async_register("notify", PHONE.notify_service, capture)
    unrelated = Context(user_id="another-user")
    await hass.services.async_call(
        DOMAIN,
        "set_ringer_mode",
        {"device_id": "phone", "mode": "normal"},
        blocking=True,
        context=unrelated,
    )
    repeated.clear()
    await asyncio.wait_for(repeated.wait(), 5)
    sounds = [call for call in calls if call.data["message"] == "Finding phone"]
    assert len(sounds) == 2
    assert all(call.context is context for call in sounds)
    assert (
        next(
            call for call in calls if call.data["message"] == "command_ringer_mode"
        ).context
        is unrelated
    )


async def test_prompt_survives_real_storage_and_entry_reload(server, tmp_path):
    hass, calls = server
    config_entry = entry()
    await async_setup_entry(hass, config_entry)
    response = await hass.services.async_call(
        DOMAIN,
        "ask_yes_no",
        {"device_id": "phone", "title": "Private title", "message": "Private message"},
        blocking=True,
        return_response=True,
    )
    token = calls[-1].data["data"]["actions"][0]["action"]
    saved = json.loads((tmp_path / ".storage" / STORE_KEY).read_text(encoding="utf-8"))
    assert "Private title" not in json.dumps(saved)
    assert "Private message" not in json.dumps(saved)
    await async_unload_entry(hass, config_entry)

    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await manager._async_ensure_loaded()
    events = []
    unsubscribe = hass.bus.async_listen(EVENT_NOTIFICATION_ACTION, events.append)
    context = Context()
    hass.bus.async_fire(
        EVENT_MOBILE_APP_NOTIFICATION_ACTION, {"action": token}, context=context
    )
    await asyncio.wait_for(hass.async_block_till_done(), 1)
    unsubscribe()
    assert len(events) == 1
    assert events[0].data["session_id"] == response["devices"][0]["session_id"]
    assert events[0].data["action_id"] == "yes"
    assert events[0].data["device_id"] == PHONE.device_id
    assert events[0].context is context


async def test_unload_during_slow_clear_cannot_revive_acknowledged_alert(
    server, tmp_path
):
    hass, calls = server
    config = entry()
    await async_setup_entry(hass, config)
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await hass.services.async_call(
        DOMAIN,
        "notify_until_acknowledged",
        {
            "device_id": "phone",
            "title": "Door",
            "message": "Resume until answered",
            "resume_after_restart": True,
        },
        blocking=True,
    )
    token = calls[-1].data["data"]["actions"][0]["action"]
    entered, release = asyncio.Event(), asyncio.Event()
    closing = asyncio.Event()
    manager._unsubscribers.append(closing.set)

    async def slow_clear(call):
        assert call.data["message"] == "clear_notification"
        entered.set()
        await release.wait()

    hass.services.async_register("notify", PHONE.notify_service, slow_clear)
    events = []
    unsubscribe = hass.bus.async_listen(EVENT_NOTIFICATION_ACKNOWLEDGED, events.append)
    hass.bus.async_fire(EVENT_MOBILE_APP_NOTIFICATION_ACTION, {"action": token})
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            unload = asyncio.create_task(async_unload_entry(hass, config))
            await closing.wait()
    finally:
        release.set()
    assert await asyncio.wait_for(unload, 2)
    await hass.async_block_till_done()
    unsubscribe()
    assert len(events) == 1
    path = tmp_path / ".storage" / STORE_KEY
    assert not json.loads(path.read_text(encoding="utf-8"))["data"]["acknowledgements"]
    await async_setup_entry(hass, entry())
    restarted = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await restarted._async_ensure_loaded()
    assert not restarted.acknowledgements


async def test_session_store_removed_only_on_entry_deletion(server, tmp_path):
    hass, _calls = server
    config = entry()
    await async_setup_entry(hass, config)
    await hass.services.async_call(
        DOMAIN,
        "notify_until_acknowledged",
        {
            "device_id": "phone",
            "title": "Test",
            "message": "Private alert",
            "resume_after_restart": True,
        },
        blocking=True,
    )
    path = tmp_path / ".storage" / STORE_KEY
    await async_unload_entry(hass, config)
    assert "Private alert" in path.read_text(encoding="utf-8")
    await async_remove_entry(hass, config)
    assert not path.exists()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ({}, "yes"),
        ({"answer_type": "text"}, "reply"),
        ({"answer_type": "choice", "choices": [{"id": "red", "title": "Red"}]}, "red"),
    ],
)
async def test_script_waiter_catches_response_inside_send(
    server, monkeypatch, question, expected
):
    hass, calls = server
    await async_setup_entry(hass, entry())
    monkeypatch.setattr(
        "custom_components.android_device_control.notifications.REPLY_CLEAR_DELAY", 0
    )
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]

    async def immediate_reply(call):
        calls.append(call)
        data = call.data["data"]
        if "actions" not in data:
            return
        assert data["timeout"] == 10
        assert 8000 < data["ttl"] <= 10000
        assert data["priority"] == "high"
        answer = {
            "action": data["actions"][0]["action"],
            "webhook_id": PHONE.webhook_id,
        }
        if expected == "reply":
            answer["reply_text"] = "I'm here"
        # Deliver before notify returns to exercise the pending-send path.
        hass.bus.async_fire(EVENT_MOBILE_APP_NOTIFICATION_ACTION, answer)
        await asyncio.sleep(0)
        assert not manager._waiters or next(iter(manager._waiters.values())).done()

    hass.services.async_register("notify", PHONE.notify_service, immediate_reply)
    result = await hass.services.async_call(
        DOMAIN,
        "ask_and_wait",
        {
            "device_id": "phone",
            "title": "Question",
            "message": "Ready?",
            "timeout": "00:00:10",
            **question,
        },
        blocking=True,
        return_response=True,
    )
    await hass.async_block_till_done()
    await asyncio.gather(*manager._requests)
    assert result["status"] == "answered"
    assert result["device_id"] == "phone"
    assert result["action_id"] == expected
    assert result["group_id"]
    assert result["session_id"]
    assert result.get("response_text") == ("I'm here" if expected == "reply" else None)
    assert not manager._waiters
    assert not manager.prompts
    assert calls[-1].data["message"] == "clear_notification"
    assert calls[-1].data["data"]["tag"] == calls[0].data["data"]["tag"]


@pytest.mark.parametrize("service", ["test_phone", "ask_and_wait"])
async def test_timed_actions_discard_timed_out_waiters(server, service):
    hass, calls = server
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await manager._async_ensure_loaded()
    data = {"device_id": "phone", "timeout": 0.1}
    if service == "ask_and_wait":
        data.update(title="Question", message="Ready?")
    result = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=True
    )
    if service == "test_phone":
        device = result["devices"][0]
        assert device["status"] == "timeout"
        assert not device["received"]
        assert device["latency_ms"] is None
    else:
        assert result["status"] == "timeout"
        await asyncio.gather(*manager._requests, return_exceptions=True)
        assert calls[-1].data["message"] == "clear_notification"
    assert not manager.prompts
    assert not manager.confirmations
    assert not manager._waiters


async def test_test_phone_measures_only_a_correlated_receipt(server):
    hass, calls = server
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]

    received = []

    async def echo(call):
        calls.append(call)
        data = call.data["data"]
        assert data["confirmation"]
        assert data["priority"] == "high"
        assert data["timeout"] == 10
        assert data["ttl"] == 1
        for webhook in ("wrong", PHONE.webhook_id):
            hass.bus.async_fire(
                EVENT_MOBILE_APP_NOTIFICATION_RECEIVED,
                {"titleLocKey": data["titleLocKey"], "webhook_id": webhook},
            )
            await asyncio.sleep(0)
            received.append(
                not manager._waiters or next(iter(manager._waiters.values())).done()
            )

    hass.services.async_register("notify", PHONE.notify_service, echo)
    result = await hass.services.async_call(
        DOMAIN,
        "test_phone",
        {"device_id": "phone", "timeout": 1},
        blocking=True,
        return_response=True,
    )
    await asyncio.gather(*manager._requests)
    assert received == [False, True]
    (device,) = result["devices"]
    assert device["status"] == "received"
    assert device["received"]
    assert 0 <= device["latency_ms"] < 1000
    assert calls[0].data["data"]["titleLocKey"] == f"adc:{device['session_id']}"
    assert not manager.confirmations
    assert not manager._waiters


@pytest.mark.parametrize("service", ["ask_and_wait", "test_phone"])
async def test_pending_script_action_resolves_on_unload(server, service):
    hass, calls = server
    config = entry()
    await async_setup_entry(hass, config)
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    data = {"device_id": "phone"}
    if service == "ask_and_wait":
        data.update(title="Question", message="Ready?")
    sent = asyncio.Event()

    async def notify(call):
        calls.append(call)
        hass.loop.call_soon(sent.set)

    hass.services.async_register("notify", PHONE.notify_service, notify)
    dispatch = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, service, data, blocking=True, return_response=True
        )
    )
    async with asyncio.timeout(2):
        await sent.wait()
        await async_unload_entry(hass, config)
        result = await dispatch
    if service == "test_phone":
        result = result["devices"][0]
    assert result["status"] == "cancelled"
    assert not manager._waiters


@pytest.mark.parametrize(
    ("percentage", "expected"), [(0, [1, 0]), (50, [4, 8]), ("100", [7, 15])]
)
async def test_percentages_use_per_phone_sensor_bounds_and_ignore_wrong_devices(
    server, monkeypatch, percentage, expected, caplog
):
    hass, calls = server
    await async_setup_entry(hass, entry())
    targets = {
        key: AndroidTarget(key, key, "hook-" + key, "mobile_app_" + key)
        for key in ("first", "second", "mismatch", "disabled")
    }
    monkeypatch.setattr(
        services_module,
        "resolve_android_targets",
        lambda _hass, ids: [targets[i] for i in ids],
    )
    register_routes(hass, *targets.values())
    ids = {f"hook-{key}_volume_music": f"sensor.renamed_{key}" for key in targets}
    entries = {
        entity: SimpleNamespace(
            device_id="other" if key == "mismatch" else key, disabled=key == "disabled"
        )
        for key, entity in zip(targets, ids.values(), strict=True)
    }
    registry = SimpleNamespace(
        async_get_entity_id=lambda domain, platform, unique_id: ids[unique_id],
        async_get=entries.get,
    )
    monkeypatch.setattr(audio.er, "async_get", lambda _hass: registry)
    hass.states.async_set("sensor.renamed_first", "3", {"min": 1, "max": 7})
    hass.states.async_set("sensor.renamed_second", "5.0", {"min": 0, "max": 15})

    async def record(call):
        calls.append(call)

    for target in targets.values():
        hass.services.async_register("notify", target.notify_service, record)
    await hass.services.async_call(
        DOMAIN,
        "set_volume",
        {"device_id": list(targets), "stream": "media", "percentage": percentage},
        blocking=True,
    )
    assert [call.data["data"]["command"] for call in calls] == expected
    assert "mismatch" in caplog.text
    assert "disabled" in caplog.text


async def test_script_answer_does_not_wait_for_a_slow_sibling(server, monkeypatch):
    hass, calls = server
    tablet = AndroidTarget("tablet", "Tablet", "webhook-tablet", "mobile_app_tablet")
    register_routes(hass, tablet)
    monkeypatch.setattr(
        services_module, "resolve_android_targets", lambda *_: [PHONE, tablet]
    )
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_tablet(call):
        if call.data["message"] == "Ready?":
            entered.set()
            await release.wait()
        calls.append(call)

    async def fast_phone(call):
        calls.append(call)
        if call.data["message"] == "Ready?":
            await entered.wait()
            hass.bus.async_fire(
                EVENT_MOBILE_APP_NOTIFICATION_ACTION,
                {"action": call.data["data"]["actions"][0]["action"]},
            )

    hass.services.async_register("notify", PHONE.notify_service, fast_phone)
    hass.services.async_register("notify", tablet.notify_service, slow_tablet)
    try:
        async with asyncio.timeout(2):
            result = await hass.services.async_call(
                DOMAIN,
                "ask_and_wait",
                {
                    "device_id": ["phone", "tablet"],
                    "title": "Ready",
                    "message": "Ready?",
                },
                blocking=True,
                return_response=True,
            )
        assert result["status"] == "answered"
        assert result["device_id"] == "phone"
    finally:
        release.set()
        await asyncio.gather(*manager._requests, return_exceptions=True)
        await hass.async_block_till_done()
    assert not manager.prompts
    assert {
        call.data["target"][0]
        for call in calls
        if call.data["message"] == "clear_notification"
    } == {"webhook-phone", "webhook-tablet"}


async def test_timeout_does_not_wait_for_slow_clear_and_rejects_late_answers(server):
    hass, calls = server
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await manager._async_ensure_loaded()
    entered, release = asyncio.Event(), asyncio.Event()
    events = []
    hass.bus.async_listen(EVENT_NOTIFICATION_ACTION, events.append)

    async def slow_clear(call):
        calls.append(call)
        if call.data["message"] == "clear_notification":
            entered.set()
            await release.wait()

    hass.services.async_register("notify", PHONE.notify_service, slow_clear)
    try:
        async with asyncio.timeout(2):
            result = await hass.services.async_call(
                DOMAIN,
                "ask_and_wait",
                {
                    "device_id": "phone",
                    "title": "Ready",
                    "message": "Ready?",
                    "timeout": 0.1,
                },
                blocking=True,
                return_response=True,
            )
            assert result["status"] == "timeout"
            await entered.wait()
            hass.bus.async_fire(
                EVENT_MOBILE_APP_NOTIFICATION_ACTION,
                {"action": calls[0].data["data"]["actions"][0]["action"]},
            )
    finally:
        release.set()
        await asyncio.gather(*manager._requests, return_exceptions=True)
        await hass.async_block_till_done()
    assert not events
    assert not manager.prompts


async def test_phone_test_returns_diagnostic_for_an_unregistered_device(
    server, monkeypatch
):
    hass, calls = server
    await async_setup_entry(hass, entry())

    def missing(*_args):
        raise HomeAssistantError("Registration no longer exists")

    monkeypatch.setattr(services_module, "resolve_android_targets", missing)
    result = await hass.services.async_call(
        DOMAIN,
        "test_phone",
        {"device_id": "removed"},
        blocking=True,
        return_response=True,
    )
    (device,) = result["devices"]
    assert device["status"] == "error"
    assert device["error"] == "Registration no longer exists"
    assert device["latency_ms"] is None
    assert not calls


@pytest.mark.parametrize("service", ["ask_and_wait", "test_phone"])
async def test_unload_drains_a_waiting_send_even_before_dispatch_returns(
    server, service
):
    hass, _calls = server
    config = entry()
    await async_setup_entry(hass, config)
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    entered, finished = asyncio.Event(), asyncio.Event()

    async def stall(_call):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    hass.services.async_register("notify", PHONE.notify_service, stall)
    data = {"device_id": "phone"}
    if service == "ask_and_wait":
        data.update(title="Ask", message="Ready?", confirm_delivery=True)
    request = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, service, data, blocking=True, return_response=True
        )
    )
    async with asyncio.timeout(2):
        await entered.wait()
        await async_unload_entry(hass, config)
        result = await request
        await finished.wait()
    if service == "test_phone":
        result = result["devices"][0]
    assert result["status"] == "cancelled"
    assert not manager._waiters
    assert not manager._requests
    assert not manager.prompts
    assert not manager.confirmations


async def test_failed_load_preserves_existing_file_and_retries(
    server, tmp_path, monkeypatch
):
    hass, _ = server
    recorder = Recorder()
    manager = NotificationManager(hass, recorder.send)
    alert = await manager.async_start_acknowledgement(
        PHONE, ack_options(resume_after_restart=True)
    )
    await manager.async_shutdown()
    path = tmp_path / ".storage" / STORE_KEY
    before = path.read_bytes()
    original = Store.async_load

    async def fail_once(self):
        if self.key == STORE_KEY:
            monkeypatch.setattr(Store, "async_load", original)
            raise HomeAssistantError("simulated temporary failure")
        return await original(self)

    monkeypatch.setattr(Store, "async_load", fail_once)
    manager = NotificationManager(hass, recorder.send)
    try:
        with pytest.raises(
            HomeAssistantError, match="Cannot read notification sessions"
        ):
            await manager.async_start_acknowledgement(PHONE, ack_options(tag="other"))
        await manager._async_save()
        assert path.read_bytes() == before
        assert len(recorder.calls) == 1
        await manager.async_start_acknowledgement(PHONE, ack_options(tag="other"))
        assert manager.acknowledgements[alert.key].session_id == alert.session_id
        assert len(json.loads(path.read_text())["data"]["acknowledgements"]) == 2
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize(
    "service", ["notify", "ask_yes_no", "notify_until_acknowledged"]
)
@pytest.mark.parametrize("message", ["clear_notification", "remove_channel"])
async def test_plain_text_does_not_dispatch_commands(server, service, message):
    hass, calls = server
    await async_setup_entry(hass, entry())
    data = {
        "device_id": "phone",
        "title": "Status",
        "message": message,
        "channel": "Important",
        "tag": "door",
    }
    with pytest.raises(vol.Invalid, match="reserved Companion command"):
        await hass.services.async_call(DOMAIN, service, data, blocking=True)
    assert not calls
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    assert not manager.acknowledgements
    assert not manager.prompts


@pytest.mark.parametrize(
    ("confirm", "fail"), [(True, False), (False, False), (True, True)]
)
async def test_question_timeout_reports_only_its_own_receipts(
    server, tmp_path, monkeypatch, confirm, fail
):
    hass, calls = server
    tablet = AndroidTarget("tablet", "Tablet", "webhook-tablet", "mobile_app_tablet")
    register_routes(hass, tablet)
    monkeypatch.setattr(
        services_module, "resolve_android_targets", lambda *_: [PHONE, tablet]
    )
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await manager._async_ensure_loaded()

    async def echo(call):
        if call.data["message"] == "clear_notification":
            return
        calls.append(call)
        data = call.data["data"]
        if fail and call.service == tablet.notify_service:
            raise OSError("offline")
        if not confirm:
            return
        hass.bus.async_fire(
            EVENT_MOBILE_APP_NOTIFICATION_RECEIVED,
            {"titleLocKey": data["titleLocKey"], "webhook_id": PHONE.webhook_id},
        )
        await asyncio.sleep(0)

    for target in (PHONE, tablet):
        hass.services.async_register("notify", target.notify_service, echo)
    result = await hass.services.async_call(
        DOMAIN,
        "ask_and_wait",
        {
            "device_id": ["phone", "tablet"],
            "title": "Choose",
            "message": "Ready?",
            "timeout": 0.3,
            "channel": "Parcel",
            "importance": "low",
            "color": "#00ff00",
            **({} if confirm else {"confirm_delivery": False}),
        },
        blocking=True,
        return_response=True,
    )
    await asyncio.gather(*manager._requests, return_exceptions=True)
    assert result["status"] == "timeout"
    assert result["received"] is (True if confirm else None)
    first, second = result["devices"]
    assert first["received"] is (True if confirm else None)
    assert first["dispatched"]
    assert second["dispatched"] is not fail
    if fail:
        assert "offline" in second["error"]
    assert second["received"] is (False if confirm and not fail else None)
    assert second["latency_ms"] is None
    if confirm:
        assert first["latency_ms"] >= 0
    assert not manager.confirmations
    saved = (tmp_path / ".storage" / STORE_KEY).read_text(encoding="utf-8")
    assert len(calls) == 2
    for call in calls:
        data = call.data["data"]
        assert data["channel"] == "Parcel"
        assert data["importance"] == "low"
        assert data["color"] == "#00ff00"
        assert data.get("confirmation", False) is confirm
        if confirm:
            assert data["titleLocKey"].removeprefix("adc:") not in saved


async def test_media_package_resolves_per_phone_without_guessing(
    server, monkeypatch, caplog
):
    hass, calls = server
    await async_setup_entry(hass, entry())
    targets = {
        key: AndroidTarget(key, key, "hook-" + key, "mobile_app_" + key)
        for key in (
            "first",
            "second",
            "ambiguous",
            "mismatch",
            "disabled",
            "broken",
            "stale",
        )
    }
    monkeypatch.setattr(
        services_module,
        "resolve_android_targets",
        lambda _hass, ids: [targets[i] for i in ids],
    )
    register_routes(hass, *targets.values())
    ids = {f"hook-{key}_media_session": f"sensor.renamed_{key}" for key in targets}
    entries = {
        entity: SimpleNamespace(
            device_id="other" if key == "mismatch" else key, disabled=key == "disabled"
        )
        for key, entity in zip(targets, ids.values(), strict=True)
    }
    registry = SimpleNamespace(
        async_get_entity_id=lambda domain, platform, unique_id: ids.get(unique_id),
        async_get=entries.get,
    )
    monkeypatch.setattr(audio.er, "async_get", lambda _hass: registry)

    async def record(call):
        calls.append(call)

    for target in targets.values():
        hass.services.async_register("notify", target.notify_service, record)
        hass.states.async_set(
            f"sensor.renamed_{target.device_id}",
            "Playing",
            {"playback_state_com.example.video": "Playing"},
        )
    hass.states.async_set(
        "sensor.renamed_first",
        "Playing",
        {
            "playback_state_com.player.one": "Playing",
            "playback_state_com.other": "Paused",
        },
    )
    hass.states.async_set(
        "sensor.renamed_second", "Paused", {"playback_state_com.music.two": "Paused"}
    )
    hass.states.async_set(
        "sensor.renamed_ambiguous",
        "Playing",
        {"playback_state_com.a": "Playing", "playback_state_com.b": "Playing"},
    )
    hass.states.async_set(
        "sensor.renamed_broken", "Playing", {"playback_state_invalid!": "Playing"}
    )
    hass.states.async_set(
        "sensor.renamed_stale", "unavailable", {"playback_state_com.stale": "Playing"}
    )
    await hass.services.async_call(
        DOMAIN,
        "media_control",
        {"device_id": list(targets), "media_command": "play_pause"},
        blocking=True,
    )
    assert [call.data["data"]["media_package_name"] for call in calls] == [
        "com.player.one",
        "com.music.two",
    ]
    assert all(call.data["data"]["ttl"] == 1 for call in calls)
    assert "ambiguous" in caplog.text
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            DOMAIN,
            "media_control",
            {"device_id": "ambiguous", "media_command": "pause"},
            blocking=True,
        )
    assert raised.value.translation_key == "media_session_unavailable"
    await hass.services.async_call(
        DOMAIN,
        "media_control",
        {
            "device_id": "ambiguous",
            "media_command": "pause",
            "app": "com.spotify.music",
        },
        blocking=True,
    )
    assert calls[-1].data["data"]["media_package_name"] == "com.spotify.music"


@pytest.mark.parametrize("prior", [None, "other", "flight"])
async def test_reload_preserves_inflight_alert_owner(server, prior):
    hass, calls = server
    config = entry()
    await async_setup_entry(hass, config)
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]

    async def send(tag):
        await hass.services.async_call(
            DOMAIN,
            "notify_until_acknowledged",
            {"device_id": "phone", "tag": tag, "title": "Test", "message": "Water"},
            blocking=True,
        )

    if prior:
        await send(prior)
    entered, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    manager._unsubscribers.append(closing.set)

    async def hold(call):
        calls.append(call)
        entered.set()
        await release.wait()

    hass.services.async_register("notify", PHONE.notify_service, hold)
    task = asyncio.create_task(send("flight"))
    async with asyncio.timeout(4):
        await entered.wait()
        token = calls[-1].data["data"]["actions"][0]["action"]
        unloading = asyncio.create_task(async_unload_entry(hass, config))
        await closing.wait()
        release.set()
        with pytest.raises(HomeAssistantError):
            await task
        assert await unloading
    await async_setup_entry(hass, config)
    new = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    await new._async_ensure_loaded()
    events = []
    unsub = hass.bus.async_listen(EVENT_NOTIFICATION_ACKNOWLEDGED, events.append)
    for _ in range(2):
        await new._async_handle_action(SimpleNamespace(data={"action": token}))
    await hass.async_block_till_done()
    unsub()
    assert [event.data["tag"] for event in events] == ["flight"]
    assert {s.options.tag for s in new.acknowledgements.values()} == (
        {"other"} if prior == "other" else set()
    )


async def test_restart_script_preserves_first_delivered_button(server):
    hass, calls = server
    await async_setup_entry(hass, entry())
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_first(call):
        calls.append(call)
        if len(calls) == 1:
            entered.set()
            await release.wait()

    hass.services.async_register("notify", PHONE.notify_service, hold_first)
    action = {
        "action": f"{DOMAIN}.notify_until_acknowledged",
        "data": {"device_id": "phone", "title": "Test", "message": "Water"},
    }
    script = Script(
        hass, cv.SCRIPT_SCHEMA([action]), "Alert", DOMAIN, script_mode="restart"
    )
    async with asyncio.timeout(5):
        first = asyncio.create_task(script.async_run({}, Context()))
        try:
            await entered.wait()
            await script.async_run({}, Context())
        finally:
            release.set()
        (outcome,) = await asyncio.gather(first, return_exceptions=True)
        assert not isinstance(outcome, Exception)
    assert len(calls) == 2
    fired = []
    remove = hass.bus.async_listen(EVENT_NOTIFICATION_ACKNOWLEDGED, fired.append)
    for call in calls[:2]:
        token = call.data["data"]["actions"][0]["action"]
        await manager._async_handle_action(SimpleNamespace(data={"action": token}))
    await hass.async_block_till_done()
    remove()
    assert [event.data["tag"] for event in fired] == [
        c.data["data"]["tag"] for c in calls[:2]
    ]
    assert not manager._pending_acknowledgements
