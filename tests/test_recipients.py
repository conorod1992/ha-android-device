"""Exercise recipient expansion before dispatch, including shared logins."""

import asyncio
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.core import ServiceCall, State
from homeassistant.exceptions import ServiceValidationError

from custom_components.android_device_control import recipients, services
from custom_components.android_device_control.const import (
    DATA_NOTIFICATION_MANAGER,
    DOMAIN,
)
from custom_components.android_device_control.device import AndroidTarget
from custom_components.android_device_control.notifications import NotificationManager

from .mobile_app import register_routes
from .test_escalation import advance
from .test_notifications import FakeStore
from .test_services import FakeBus, FakeServices


@pytest.fixture
async def household(monkeypatch):
    entries, devices = {}, {}
    for key, area, user in (
        ("android", "kitchen", "shared"),
        ("tablet", "lounge", "shared"),
        ("ios", "lounge", "shared"),
        ("disabled", "kitchen", "shared"),
        ("guest", "lounge", "guest"),
    ):
        entries[key] = SimpleNamespace(
            data={"os_name": "iOS" if key == "ios" else "Android", "user_id": user}
        )
        devices[key] = SimpleNamespace(id=key, area_id=area, disabled=key == "disabled")
    people = {
        "person.alice": State(
            "person.alice",
            "home",
            {"device_trackers": ["device_tracker.alice"], "user_id": "shared"},
        ),
        "person.bob": State(
            "person.bob",
            "work",
            {"device_trackers": ["device_tracker.router"], "user_id": "shared"},
        ),
        "person.charlie": State("person.charlie", "unknown", {"user_id": "guest"}),
    }
    trackers = {
        "device_tracker.alice": SimpleNamespace(
            device_id="android", platform="mobile_app"
        ),
        "device_tracker.router": SimpleNamespace(device_id="guest", platform="router"),
    }
    monkeypatch.setattr(
        recipients.dr, "async_get", lambda _hass: SimpleNamespace(async_get=devices.get)
    )
    monkeypatch.setattr(
        recipients.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=trackers.get),
    )
    monkeypatch.setattr(
        services,
        "resolve_android_targets",
        lambda _hass, ids: [AndroidTarget(i, i, i, "mobile_app_" + i) for i in ids],
    )
    hass = SimpleNamespace(
        data={"mobile_app": {"config_entries": entries, "devices": devices}},
        services=FakeServices(),
        bus=FakeBus(),
        states=SimpleNamespace(
            async_all=lambda domain: list(people.values()),
            is_state=lambda key, state: people[key].state == state,
        ),
    )
    hass.async_create_background_task = lambda coro, name: asyncio.create_task(
        coro, name=name
    )
    register_routes(hass, *services.resolve_android_targets(hass, list(devices)))
    services.async_register_services(hass)
    yield hass
    await services.async_unregister_services(hass)


async def send(hass, **kwargs):
    data = hass.services.schemas["notify"]({"message": "Ready?", **kwargs})
    result = await hass.services.handlers["notify"](
        ServiceCall(hass, DOMAIN, "notify", data)
    )
    return [item["device_id"] for item in result["devices"]]


async def test_person_tracker_precedes_login_and_area_uses_registry(household):
    assert await send(household, person_entity_id="person.alice") == ["android"]
    assert await send(household, person_entity_id=["person.bob"]) == ["tablet"]
    assert await send(household, area_id="lounge") == ["guest", "tablet"]
    assert await send(
        household,
        area_id=["kitchen"],
        person_entity_id="person.alice",
        device_id=["android"],
    ) == ["android"]
    assert len(household.services.calls) == 5
    assert "home_only" not in household.services.calls[-1][2].get("data", {})


async def test_presence_applies_to_the_entire_selection(household):
    assert await send(household, home_only=True) == ["android"]
    assert await send(
        household, home_only=True, area_id=["lounge", "kitchen"], device_id="tablet"
    ) == ["android"]
    for fields in (
        {},
        {"person_entity_id": "person.missing"},
        {"area_id": "garage"},
        {"area_id": "missing", "home_only": True},
        {"person_entity_id": "person.missing", "home_only": True},
        {"device_id": "missing", "home_only": True},
    ):
        with pytest.raises(ServiceValidationError):
            await send(household, **fields)
    assert await send(household, area_id="lounge", home_only=True) == []
    assert await send(household, person_entity_id="person.bob", home_only=True) == []
    assert len(household.services.calls) == 2


async def test_empty_filters_never_widen_into_a_broadcast(household):
    for key in ("device_id", "person_entity_id", "area_id"):
        with pytest.raises(vol.Invalid):
            await send(household, home_only=True, **{key: []})
    with pytest.raises(vol.Invalid):
        household.services.schemas["find_phone"]({"home_only": True})
    assert not household.services.calls


async def invoke(hass, name, **kwargs):
    data = hass.services.schemas[name](kwargs)
    return await hass.services.handlers[name](ServiceCall(hass, DOMAIN, name, data))


@pytest.mark.parametrize(
    ("action", "options"),
    [
        ("notify", {"message": "M"}),
        ("notify_urgent", {"message": "M", "confirm_delivery": True}),
        ("notify_until_acknowledged", {"message": "M", "title": "T"}),
        ("ask_yes_no", {"message": "M", "title": "T"}),
        ("ask_and_wait", {"message": "M", "title": "T"}),
        ("test_phone", {}),
        ("stop_notify_until_acknowledged", {"tag": "door"}),
        ("clear_notification", {"tag": "door"}),
    ],
)
async def test_empty_home_is_a_successful_no_op(household, action, options):
    household.states.is_state = lambda *_: False
    result = await invoke(household, action, home_only=True, **options)
    if action == "clear_notification":
        assert result is None
    elif action != "stop_notify_until_acknowledged":
        assert result == {"status": "no_recipients", "devices": []}
    else:
        assert result == {"devices": []}
    assert not household.services.calls


@pytest.mark.parametrize(
    "selection",
    [
        {"home_only": True},
        {"person_entity_id": "person.alice", "home_only": True},
        {"area_id": "kitchen", "home_only": True},
    ],
)
async def test_stop_matches_original_selection_without_contacting_arrivals(
    household, selection
):
    initial = await invoke(
        household, "notify_until_acknowledged", title="T", message="M", **selection
    )
    household.states.is_state = lambda key, _: key == "person.bob"
    stopped = await invoke(
        household, "stop_notify_until_acknowledged", tag=initial["tag"], **selection
    )
    assert [item["device_id"] for item in stopped["devices"]] == ["android"]
    assert stopped["devices"][0]["active_session_stopped"]
    assert household.services.calls[-1][2]["data"]["tag"] == initial["tag"]
    assert not (await invoke(household, "list_active_alerts"))["alerts"]


async def test_generated_alert_batch_and_precise_stop(household):
    start, stop = "notify_until_acknowledged", "stop_notify_until_acknowledged"
    kwargs = {
        "device_id": ["android", "tablet"],
        "title": "Private",
        "message": "Private alert",
    }
    water = await invoke(household, start, **kwargs)
    parcel = await invoke(household, start, **kwargs)
    assert water["tag"] != parcel["tag"]
    assert len({item["session_id"] for item in water["devices"]}) == 2
    assert {item["group_id"] for item in water["devices"]} == {water["group_id"]}
    listing = await invoke(household, "list_active_alerts")
    assert listing["count"] == 4
    for private in ("Private", "action_token", "webhook", "notify_service"):
        assert private not in str(listing)
    assert all(
        item["attempts"] == 1 and item["status"] == "repeating"
        for item in listing["alerts"]
    )
    with pytest.raises(ServiceValidationError, match="Specify a tag"):
        await invoke(household, stop, device_id="android")
    with pytest.raises(ServiceValidationError, match="alone"):
        await invoke(household, stop, group_id=water["group_id"], tag=parcel["tag"])
    await invoke(household, stop, session_id=water["devices"][0]["session_id"])
    await invoke(household, stop, group_id=parcel["group_id"])
    assert (await invoke(household, stop, group_id=parcel["group_id"]))["devices"] == []
    listing = await invoke(household, "list_active_alerts")
    assert listing["count"] == 1
    assert listing["alerts"][0]["tag"] == water["tag"]
    assert listing["alerts"][0]["device_id"] == "tablet"
    assert (await invoke(household, stop, device_id="tablet", tag=water["tag"]))[
        "devices"
    ][0]["active_session_stopped"]


async def test_old_id_cannot_stop_explicit_same_tag_replacement(household):
    kwargs = {"device_id": "android", "title": "T", "message": "M", "tag": "door"}
    old = await invoke(household, "notify_until_acknowledged", **kwargs)
    new = await invoke(household, "notify_until_acknowledged", **kwargs)
    result = await invoke(
        household, "stop_notify_until_acknowledged", group_id=old["group_id"]
    )
    assert result["devices"] == []
    listing = await invoke(household, "list_active_alerts")
    assert [item["group_id"] for item in listing["alerts"]] == [new["group_id"]]
    assert len(household.services.calls) == 2


@pytest.mark.parametrize("resume", [False, True])
async def test_stop_matches_snapshot_after_reload_without_persisting_person(
    household, resume
):
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    store = manager._store = FakeStore()
    selection = {"person_entity_id": "person.alice", "home_only": True}
    initial = await invoke(
        household,
        "notify_until_acknowledged",
        title="T",
        message="M",
        resume_after_restart=resume,
        **selection,
    )
    await manager.async_shutdown()
    assert "person.alice" not in str(store.data)
    household.states.is_state = lambda *_: False
    household.bus.async_fire = lambda *_args, **_kwargs: None
    household.data[DOMAIN][DATA_NOTIFICATION_MANAGER] = NotificationManager(
        household, manager._send, store
    )
    listing = await invoke(household, "list_active_alerts")
    assert listing["count"] == 1
    assert listing["alerts"][0]["status"] == ("repeating" if resume else "retained")
    stopped = await invoke(
        household, "stop_notify_until_acknowledged", tag=initial["tag"], **selection
    )
    assert stopped["devices"][0]["session_id"] == initial["devices"][0]["session_id"]
    assert household.services.calls[-1][2]["message"] == "clear_notification"
    assert not (await invoke(household, "list_active_alerts"))["alerts"]


async def test_select_backup_person_and_stop_all_original_recipients(
    household, monkeypatch
):
    action = await invoke(
        household,
        "notify_until_acknowledged",
        home_only=True,
        backup_person="person.bob",
        backup_device_id=["android", "tablet"],
        title="Door",
        message="Open",
        repeat_interval=60,
        max_attempts=2,
        escalation_channel="Loud",
    )
    assert action["backup_device_ids"] == ["tablet"]
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    first = next(iter(manager.acknowledgements.values()))
    await advance(manager, monkeypatch, first.created_at + 61)
    listing = await invoke(household, "list_active_alerts")
    assert listing["count"] == 2
    assert {item["device_id"] for item in listing["alerts"] if item["backup"]} == {
        "tablet"
    }
    assert household.services.calls[-1][2]["data"]["channel"] == "Loud"
    household.states.is_state = lambda *_: False
    stopped = await invoke(
        household, "stop_notify_until_acknowledged", home_only=True, tag=action["tag"]
    )
    assert len(stopped["devices"]) == 2
    assert not manager.acknowledgements


async def test_missing_backup_does_not_silence_primary(household):
    result = await invoke(
        household,
        "notify_until_acknowledged",
        device_id="android",
        title="Door",
        message="Open",
        backup_person="person.unknown",
    )
    assert result["backup_errors"]
    assert result["devices"][0]["dispatched"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"backup_after": 1},
        {"backup_device_id": "tablet", "backup_after": 2},
        {"backup_person": "person.bob", "max_attempts": 1},
    ],
)
async def test_backup_requires_a_remaining_slot(household, invalid):
    with pytest.raises(ServiceValidationError):
        await invoke(
            household,
            "notify_until_acknowledged",
            device_id="android",
            title="T",
            message="M",
            **{"max_attempts": 2, **invalid},
        )
    assert not household.services.calls


async def start_backup_alert(household, **selection):
    response = await invoke(
        household,
        "notify_until_acknowledged",
        **selection,
        backup_device_id=["tablet"],
        title="Door",
        message="Open",
        repeat_interval=60,
        max_attempts=3,
        backup_after=1,
    )
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    return response, manager, manager.acknowledgements[("android", response["tag"])]


async def stop_backup_alert(household, **selection):
    task = asyncio.create_task(
        invoke(household, "stop_notify_until_acknowledged", **selection)
    )
    for _ in range(4):
        await asyncio.sleep(0)
    assert not task.done()
    return task


@pytest.mark.parametrize("by_group_id", [False, True])
async def test_stop_prevents_backup_joining_while_waiting_for_a_reminder(
    household, monkeypatch, by_group_id
):
    action, manager, first = await start_backup_alert(household, home_only=True)
    selection = (
        {"group_id": action["group_id"]}
        if by_group_id
        else {"home_only": True, "tag": action["tag"]}
    )
    async with manager._ack_locks.get(first.key):
        # The repeat is already queued on the lock when Stop takes its snapshot.
        await advance(manager, monkeypatch, first.created_at + 61)
        stop = await stop_backup_alert(household, **selection)
    result = await stop
    await asyncio.gather(*manager._requests)
    assert result["devices"][0]["active_session_stopped"]
    assert not (await invoke(household, "list_active_alerts"))["alerts"]
    assert [call[2]["message"] for call in household.services.calls] == [
        "Open",
        "clear_notification",
    ]


async def test_stop_blocks_a_previously_scheduled_backup(
    household, monkeypatch, caplog
):
    action, manager, first = await start_backup_alert(household, home_only=True)
    backup_lock = manager._ack_locks.get(("tablet", action["tag"]))
    await backup_lock.acquire()
    try:
        await advance(manager, monkeypatch, first.created_at + 61)
        assert first.options.group.backup_started
        async with manager._ack_locks.get(first.key):
            stop = await stop_backup_alert(household, group_id=action["group_id"])
            backup_lock.release()
            await asyncio.wait_for(asyncio.gather(*manager._requests), timeout=2)
        await stop
        assert not manager.acknowledgements
        assert all(call[1] != "mobile_app_tablet" for call in household.services.calls)
        assert "Could not dispatch a backup alert" not in caplog.text
    finally:
        if backup_lock.locked():
            backup_lock.release()


async def test_stopping_one_primary_does_not_prevent_another_escalating(
    household, monkeypatch
):
    _, manager, first = await start_backup_alert(
        household, device_id=["android", "guest"]
    )
    async with manager._ack_locks.get(first.key):
        stop = await stop_backup_alert(household, session_id=first.session_id)
        await advance(manager, monkeypatch, first.created_at + 61)
    await stop
    active = await invoke(household, "list_active_alerts")
    assert {item["device_id"] for item in active["alerts"]} == {"guest", "tablet"}


async def test_cancelled_stops_do_not_disable_escalation(household, monkeypatch):
    action, manager, first = await start_backup_alert(household, home_only=True)
    async with manager._ack_locks.get(first.key):
        stops = [
            await stop_backup_alert(household, group_id=action["group_id"])
            for _ in range(2)
        ]
        for stop in stops:
            stop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop
    await advance(manager, monkeypatch, first.created_at + 61)
    active = await invoke(household, "list_active_alerts")
    assert {item["device_id"] for item in active["alerts"]} == {"android", "tablet"}


@pytest.mark.parametrize(
    ("start", "stop", "remaining"),
    [
        (
            {"person_entity_id": ["person.alice", "person.bob"]},
            {"person_entity_id": "person.alice"},
            ["tablet"],
        ),
        ({"device_id": "android"}, {"person_entity_id": "person.alice"}, []),
        (
            {"person_entity_id": "person.alice"},
            {"person_entity_id": ["person.alice", "person.bob"]},
            [],
        ),
        (
            {"device_id": ["android", "tablet"]},
            {"device_id": ["android", "tablet"], "person_entity_id": "person.alice"},
            [],
        ),
        ({"device_id": "android"}, {"area_id": "kitchen"}, []),
    ],
)
async def test_tagged_stop_resolves_overlapping_selections(
    household, start, stop, remaining
):
    await invoke(
        household,
        "notify_until_acknowledged",
        **start,
        title="T",
        message="M",
        tag="leak",
    )
    await invoke(household, "stop_notify_until_acknowledged", **stop, tag="leak")
    assert [
        r["device_id"]
        for r in (await invoke(household, "list_active_alerts"))["alerts"]
    ] == remaining


async def test_plain_stop_cannot_cancel_other_alert(household):
    alert = await invoke(
        household,
        "notify_until_acknowledged",
        device_id="android",
        title="T",
        message="M",
    )
    with pytest.raises(ServiceValidationError, match="Specify a tag"):
        await invoke(household, "stop_notify_until_acknowledged", device_id="android")
    assert (await invoke(household, "list_active_alerts"))["alerts"][0][
        "group_id"
    ] == alert["group_id"]
    await invoke(household, "stop_all_alerts")
    assert not (await invoke(household, "list_active_alerts"))["alerts"]


@pytest.mark.parametrize("replace_old", [False, True])
async def test_stop_or_replace_removes_active_backup(
    household, monkeypatch, replace_old
):
    opts = {
        "person_entity_id": "person.alice",
        "tag": "door",
        "title": "T",
        "backup_device_id": "tablet",
        "backup_after": 1,
        "max_attempts": 4,
        "repeat_interval": 60,
    }
    await invoke(household, "notify_until_acknowledged", message="first", **opts)
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    first = manager.acknowledgements["android", "door"]
    await advance(manager, monkeypatch, first.created_at + 61)
    assert len(manager.acknowledgements) == 2
    if replace_old:
        await invoke(household, "notify_until_acknowledged", message="second", **opts)
    else:
        await invoke(
            household, "stop_notify_until_acknowledged", device_id="android", tag="door"
        )
    await asyncio.gather(*manager._requests)
    assert all(x.options.message != "first" for x in manager.acknowledgements.values())
    if replace_old:
        await advance(manager, monkeypatch, first.created_at + 122)
        assert manager.acknowledgements["tablet", "door"].options.message == "second"


@pytest.mark.parametrize(
    "failure", ["away", "missing", "offline", "unloaded", "unknown", "unlinked"]
)
async def test_immediate_fallback(household, monkeypatch, failure, caplog):
    selection = {"device_id": "android"}
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    sent = []

    async def send_alert(target, _body):
        if failure == "offline" and target.device_id == "android":
            raise OSError("offline")
        sent.append(target.device_id)

    manager._send = send_alert
    if failure == "unloaded":
        original = services.resolve_android_targets

        def resolve(hass, ids):
            if ids == ["android"]:
                raise ServiceValidationError("unavailable")
            return original(hass, ids)

        monkeypatch.setattr(services, "resolve_android_targets", resolve)
    if failure == "missing":
        selection = {"person_entity_id": "person.missing"}
    if failure in ("away", "unknown", "unlinked"):
        selection = {"home_only": True}
        household.states.is_state = lambda *_: False
        if failure == "unknown":
            selection["person_entity_id"] = "person.charlie"
        if failure == "unlinked":
            household.states.async_all = lambda _: []
            with pytest.raises(ServiceValidationError, match="linked"):
                await send(household, home_only=True)
    result = await invoke(
        household,
        "notify_until_acknowledged",
        title="Leak",
        message="Water",
        backup_device_id="tablet",
        **selection,
    )
    assert result["escalated"]
    assert result["escalation_reason"] == {
        "missing": "unlinked",
        "unlinked": "unlinked",
        "unloaded": "unavailable",
        "offline": "dispatch_failed",
    }.get(failure, "no_recipients")
    assert ("Trying configured backups" in caplog.text) == (
        failure in ("missing", "unlinked", "unloaded")
    )
    assert sent == ["tablet"]
    assert result["devices"][-1]["dispatched"]
    assert (await invoke(household, "list_active_alerts"))["alerts"][0]["backup"]
    assert len((await invoke(household, "stop_all_alerts"))["devices"]) == (
        2 if failure == "offline" else 1
    )


async def test_tagged_fallback_replacement_then_primary_recovery(household):
    opts = {
        "home_only": True,
        "tag": "door",
        "title": "Test",
        "backup_device_id": "tablet",
    }
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    original = household.states.is_state
    household.states.is_state = lambda *_: False
    for message in ("first", "updated"):
        await invoke(household, "notify_until_acknowledged", message=message, **opts)
        assert manager.acknowledgements["tablet", "door"].options.message == message
    household.states.is_state = original
    await invoke(household, "notify_until_acknowledged", message="recovered", **opts)
    await asyncio.gather(*manager._requests)
    assert list(manager.acknowledgements) == [("android", "door")]


@pytest.mark.parametrize("old_backup", [False, True])
@pytest.mark.parametrize("early_ack", [False, True])
async def test_primary_retries_with_immediate_backup(
    household, monkeypatch, old_backup, early_ack
):
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    if old_backup:
        _, _, old = await start_backup_alert(household, device_id="android", tag="door")
        await advance(manager, monkeypatch, old.created_at + 61)
        assert manager.acknowledgements["tablet", "door"].options.message == "Open"
    sent = []

    async def send_alert(target, body):
        if not sent:
            sent.append("failed")
            raise OSError("offline")
        if body["message"] != "clear_notification":
            sent.append((target.device_id, body["message"]))

    manager._send = send_alert
    result = await invoke(
        household,
        "notify_until_acknowledged",
        device_id="android",
        backup_device_id="tablet",
        tag="door",
        title="Test",
        message="Updated",
        max_attempts=3,
        repeat_interval=60,
    )
    await asyncio.gather(*manager._requests)
    assert result["devices"][0]["retry_scheduled"]
    assert sent == ["failed", ("tablet", "Updated")]
    backup = manager.acknowledgements["tablet", "door"]
    if early_ack:
        await manager._async_handle_action(
            SimpleNamespace(data={"action": backup.action_token})
        )
        assert not manager.acknowledgements
    for seconds in (61, 121, 181):
        await advance(manager, monkeypatch, backup.created_at + seconds)
    assert sent.count(("android", "Updated")) == (0 if early_ack else 2)
    assert sent.count(("tablet", "Updated")) == (1 if early_ack else 3)
    assert not manager.acknowledgements


async def test_stop_one_retained_primary_preserves_others(household, monkeypatch):
    _, manager, first = await start_backup_alert(
        household, device_id=["android", "guest"], tag="multi"
    )
    await advance(manager, monkeypatch, first.created_at + 61)
    await advance(manager, monkeypatch, first.created_at + 181)
    assert len(manager.stale_acknowledgements) == 3
    await invoke(
        household, "stop_notify_until_acknowledged", session_id=first.session_id
    )
    await asyncio.gather(*manager._requests)
    remaining = {
        s.target.device_id: s.session_id
        for s in manager.stale_acknowledgements.values()
    }
    assert remaining.keys() == {"guest", "tablet"}
    await invoke(
        household, "stop_notify_until_acknowledged", session_id=remaining["guest"]
    )
    await asyncio.gather(*manager._requests)
    assert not manager.stale_acknowledgements


async def test_unlinked_person_reports_setup_error_and_still_alerts_backup(
    household, caplog
):
    household.states.async_all = lambda _: [State("person.sam", "home", {})]
    result = await invoke(
        household,
        "notify_until_acknowledged",
        person_entity_id="person.sam",
        backup_device_id="tablet",
        title="Secret title",
        message="Secret body",
    )
    assert result["escalation_reason"] == "unlinked"
    assert result["devices"][0]["device_id"] == "tablet"
    assert "Primary alert selection failed" in caplog.text
    assert "Secret" not in caplog.text


async def test_stop_unknown_tag_leaves_explicit_clear_available(household):
    result = await invoke(
        household,
        "stop_notify_until_acknowledged",
        device_id="android",
        tag="forgotten",
    )
    assert result["devices"] == []
    assert not household.services.calls
    await invoke(household, "clear_notification", device_id="android", tag="forgotten")
    assert household.services.calls[-1][2]["message"] == "clear_notification"


@pytest.mark.parametrize("backup", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_partial_primary_recovery(household, monkeypatch, backup, shared):
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    calls = []

    async def send_alert(target, body):
        if body["message"] == "clear_notification":
            return
        calls.append(target.device_id)
        if calls == ["android"]:
            raise OSError("offline")

    manager._send = send_alert
    result = await invoke(
        household,
        "notify_until_acknowledged",
        device_id=["android", "guest"],
        title="T",
        message="Updated",
        tag="door",
        repeat_interval=60,
        max_attempts=3,
        first_response_wins=shared,
        **({"backup_device_id": "tablet"} if backup else {}),
    )
    failed, working = result["devices"]
    assert not failed["dispatched"]
    assert failed["retry_scheduled"]
    assert working["dispatched"]
    assert not result.get("escalated")
    assert calls == ["android", "guest"]
    first = manager.acknowledgements["android", "door"]
    await advance(manager, monkeypatch, first.created_at + 61)
    assert calls.count("android") == 2
    assert "tablet" not in calls
    await manager._async_handle_action(
        SimpleNamespace(data={"action": first.action_token})
    )
    assert bool(manager.acknowledgements) == (not shared and not backup)
    await advance(manager, monkeypatch, first.created_at + 121)
    assert "tablet" not in calls


async def test_same_selection_replaces_offline_primary_before_old_backup(
    household, monkeypatch
):
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    _, _, old = await start_backup_alert(household, device_id="android", tag="door")
    calls = []

    async def fail_once(target, body):
        calls.append((target.device_id, body["message"]))
        if len(calls) == 1:
            raise OSError("offline")

    manager._send = fail_once
    result = await invoke(
        household,
        "notify_until_acknowledged",
        device_id="android",
        backup_device_id="tablet",
        tag="door",
        title="Test",
        message="Updated",
        max_attempts=3,
        repeat_interval=60,
    )
    assert result["devices"][0]["retry_scheduled"]
    assert old.stop_event.is_set()
    new = manager.acknowledgements[old.key]
    await manager._async_handle_action(
        SimpleNamespace(data={"action": old.action_token})
    )
    await advance(manager, monkeypatch, new.created_at + 61)
    assert calls.count(("android", "Updated")) == 2
    assert all(message == "Updated" for _, message in calls)
    await manager._async_handle_action(
        SimpleNamespace(data={"action": new.action_token})
    )
    assert not manager.acknowledgements


@pytest.mark.parametrize("change", ["stop", "replace", "selection", "failed_backup"])
async def test_delayed_retry_cannot_clobber_other_owners(household, change):
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    selection = (
        {"person_entity_id": "person.alice"}
        if change == "selection"
        else {"device_id": "android"}
    )
    _, _, old = await start_backup_alert(household, **selection, tag="door")
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(target, body):
        if body["message"] != "Updated":
            return
        if target.device_id == "android" or change == "failed_backup":
            raise OSError("offline")
        entered.set()
        await release.wait()

    manager._send = send
    async with asyncio.timeout(3):
        task = asyncio.create_task(
            invoke(
                household,
                "notify_until_acknowledged",
                device_id="android",
                backup_device_id="tablet",
                tag="door",
                title="Test",
                message="Updated",
                max_attempts=3,
                repeat_interval=60,
            )
        )
        try:
            if change != "failed_backup":
                await entered.wait()
            if change == "stop":
                await invoke(
                    household,
                    "stop_notify_until_acknowledged",
                    session_id=old.session_id,
                )
            if change == "replace":
                await invoke(
                    household,
                    "notify_until_acknowledged",
                    device_id="android",
                    tag="door",
                    title="Test",
                    message="Newest",
                )
        finally:
            release.set()
        result = await task
    assert not result["devices"][0].get("retry_scheduled")
    if change == "stop":
        assert old.key not in manager.acknowledgements
    elif change == "replace":
        assert manager.acknowledgements[old.key].options.message == "Newest"
    else:
        assert manager.acknowledgements[old.key] is old


async def test_shared_answer_during_partial_failure_cannot_revive_group(household):
    manager = household.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(target, body):
        if target.device_id == "guest":
            entered.set()
            await release.wait()
            raise OSError("offline")

    manager._send = send
    async with asyncio.timeout(3):
        task = asyncio.create_task(
            invoke(
                household,
                "notify_until_acknowledged",
                device_id=["android", "guest"],
                first_response_wins=True,
                tag="door",
                title="Test",
                message="Updated",
            )
        )
        try:
            await entered.wait()
            first = manager.acknowledgements["android", "door"]
            await manager._async_handle_action(
                SimpleNamespace(data={"action": first.action_token})
            )
        finally:
            release.set()
        result = await task
    assert not result["devices"][-1].get("retry_scheduled")
    assert not manager.acknowledgements
