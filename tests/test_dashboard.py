"""Exercise opt-in entities through Home Assistant's actual platform setup."""

import asyncio
import json
from types import MappingProxyType, SimpleNamespace

import pytest
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame, issue_registry, restore_state, translation

from custom_components.android_device_control import config_flow, dashboard, device
from custom_components.android_device_control.audio import audio_entity_id
from custom_components.android_device_control.const import (
    CONF_ALERT_COUNT,
    CONF_DASHBOARD_DEVICES,
    CONF_STOP_ALL,
    DATA_NOTIFICATION_MANAGER,
    DOMAIN,
)
from custom_components.android_device_control.device import resolve_android_target
from custom_components.android_device_control.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .test_homeassistant_lifecycle import entry


async def test_dashboard_options_default_empty_and_reject_wear_devices(monkeypatch):
    config = entry()
    flow = config_flow.AndroidDeviceControlConfigFlow.async_get_options_flow(config)
    flow.handler = config.entry_id
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_known_entry=lambda _: config)
    )
    monkeypatch.setattr(
        config_flow,
        "discover_android_devices",
        lambda _: [
            {"device_id": "phone", "metadata": {"wear_os": False}},
            {"device_id": "watch", "metadata": {"wear_os": True}},
        ],
    )
    form = await flow.async_step_init()
    assert form["data_schema"]({}) == {
        CONF_DASHBOARD_DEVICES: [],
        CONF_ALERT_COUNT: False,
        CONF_STOP_ALL: False,
    }
    invalid = await flow.async_step_init({CONF_DASHBOARD_DEVICES: ["watch"]})
    assert invalid["errors"][CONF_DASHBOARD_DEVICES] == "unsupported_device"
    selected = await flow.async_step_init({CONF_DASHBOARD_DEVICES: ["phone"]})
    assert selected["data"] == {
        CONF_DASHBOARD_DEVICES: ["phone"],
        CONF_ALERT_COUNT: False,
        CONF_STOP_ALL: False,
    }


@pytest.fixture
async def configured(tmp_path, monkeypatch, mobile_app_helpers):
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    frame.async_setup(hass)
    translation.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    dr.async_setup(hass)
    async with asyncio.timeout(10):
        await asyncio.gather(
            hass.config_entries.async_initialize(),
            *(
                registry.async_load(hass, load_empty=True)
                for registry in (dr, er, issue_registry, restore_state)
            ),
        )
    mobile = config_entries.ConfigEntry(
        data={
            "os_name": "Android",
            "webhook_id": "webhook-phone",
            "app_data": {"push_url": "https://example.invalid", "push_token": "test"},
        },
        options={},
        domain="mobile_app",
        source="user",
        title="Pixel",
        unique_id="phone",
        version=1,
        minor_version=1,
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
    )
    hass.config_entries._entries[mobile.entry_id] = mobile
    phone = dr.async_get(hass).async_get_or_create(
        config_entry_id=mobile.entry_id,
        identifiers={("mobile_app", "phone")},
        name="Pixel",
    )
    hass.config.components.add("mobile_app")
    hass.data["mobile_app"] = {
        "config_entries": {"webhook-phone": mobile},
        "devices": {"webhook-phone": phone},
        "notify": SimpleNamespace(
            registered_targets={"mobile_app_phone": "webhook-phone"}
        ),
        "local_push": {},
    }
    # Execute the installed mobile_app lookup code without optional cloud imports.
    for name in ("webhook_id_from_device_id", "supports_push", "get_notify_service"):
        monkeypatch.setattr(device, name, getattr(mobile_app_helpers, name))
    calls = []

    async def notify(call):
        calls.append(call)

    hass.services.async_register("notify", "mobile_app_phone", notify)
    config = entry()
    try:
        await hass.config_entries.async_add(config)
        assert config.state == config_entries.ConfigEntryState.LOADED
        yield hass, config, phone, calls
    finally:
        if config.state == config_entries.ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(config.entry_id)
        await hass.async_block_till_done()
        hass.import_executor.shutdown(wait=False)


async def test_controls_follow_registry_and_preserve_managers_when_disabled(configured):
    hass, config, phone, calls = configured
    registry = er.async_get(hass)
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    assert not er.async_entries_for_config_entry(registry, config.entry_id)
    controls = await enable_dashboard(hass, config, phone)
    assert controls.keys() == {"number", "select", "button"}
    target = resolve_android_target(hass, phone.id)
    slider = controls["number"]
    mode = controls["select"]
    assert hass.states.is_state(slider, "unavailable")
    assert hass.states.is_state(mode, "unavailable")
    music = registry.async_get_or_create(
        "sensor",
        "mobile_app",
        "webhook-phone_volume_music",
        device_id=phone.id,
        suggested_object_id="music",
    )
    ringer = registry.async_get_or_create(
        "sensor",
        "mobile_app",
        "webhook-phone_audio_sensor",
        device_id=phone.id,
        suggested_object_id="ringer",
    )
    hass.states.async_set(music.entity_id, "5", {"min": 0, "max": 10})
    hass.states.async_set(ringer.entity_id, "silent")
    await hass.async_block_till_done()
    assert audio_entity_id(hass, target, "audio_sensor") == ringer.entity_id
    assert hass.states.is_state(mode, "silent"), hass.states.async_all()
    assert float(hass.states.get(slider).state) == 50
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": mode, "option": "vibrate"},
        blocking=True,
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": slider, "value": 80}, blocking=True
    )
    assert [call.data["data"]["command"] for call in calls] == ["vibrate", 8]
    assert hass.states.is_state(mode, "silent")
    assert float(hass.states.get(slider).state) == 50
    registry.async_update_entity(music.entity_id, new_entity_id="sensor.renamed_music")
    hass.states.async_set("sensor.renamed_music", "8", {"min": 0, "max": 10})
    hass.states.async_set(ringer.entity_id, "vibrate")
    await hass.async_block_till_done()
    assert float(hass.states.get(slider).state) == 80
    assert hass.states.is_state(mode, "vibrate")
    registry.async_update_entity(
        "sensor.renamed_music", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.is_state(slider, "unavailable")
    registry.async_update_entity("sensor.renamed_music", disabled_by=None)
    await hass.async_block_till_done()
    hass.states.async_set("sensor.renamed_music", "6", {"min": 0, "max": 10})
    await hass.async_block_till_done()
    assert float(hass.states.get(slider).state) == 60
    registry.async_remove("sensor.renamed_music")
    await hass.async_block_till_done()
    assert hass.states.is_state(slider, "unavailable")
    await hass.services.async_call(
        "button", "press", {"entity_id": controls["button"]}, blocking=True
    )
    assert any(call.data["message"] == "Finding phone" for call in calls)
    hass.config_entries.async_update_entry(config, options={CONF_DASHBOARD_DEVICES: []})
    await hass.async_block_till_done()
    assert not er.async_entries_for_config_entry(registry, config.entry_id)
    assert hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER] is manager
    assert registry.async_get(ringer.entity_id)
    assert dr.async_get(hass).async_get(phone.id) is phone


async def enable_dashboard(hass, config, phone):
    hass.config_entries.async_update_entry(
        config, options={CONF_DASHBOARD_DEVICES: [phone.id]}
    )
    await hass.async_block_till_done()
    return {
        item.domain: item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), config.entry_id
        )
    }


@pytest.mark.parametrize("reload_while_disabled", [True, False])
async def test_controls_recover_after_device_reenabled(
    configured, reload_while_disabled
):
    hass, config, phone, _ = configured
    controls = await enable_dashboard(hass, config, phone)
    button = controls["button"]
    assert hass.states.get(button).state != "unavailable"
    devices = dr.async_get(hass)
    devices.async_update_device(phone.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    assert not hass.states.get(button) or hass.states.is_state(button, "unavailable")
    if reload_while_disabled:
        assert await hass.config_entries.async_reload(config.entry_id)
        await hass.async_block_till_done()
    devices.async_update_device(phone.id, disabled_by=None)
    await hass.async_block_till_done()
    assert hass.states.get(button)
    assert not hass.states.is_state(button, "unavailable")
    assert er.async_get(hass).async_get(button).device_id == phone.id


async def test_controls_follow_late_notify_route_and_push_registration(configured):
    hass, config, phone, calls = configured
    mobile = hass.data["mobile_app"]["config_entries"]["webhook-phone"]
    original = dict(mobile.data)
    hass.config_entries.async_update_entry(mobile, data={**original, "app_data": {}})
    hass.services.async_remove("notify", "mobile_app_phone")
    controls = await enable_dashboard(hass, config, phone)
    button = controls["button"]
    assert hass.states.is_state(button, "unavailable")

    async def notify(call):
        calls.append(call)

    hass.services.async_register("notify", "mobile_app_phone", notify)
    await hass.async_block_till_done()
    assert hass.states.is_state(button, "unavailable")
    hass.config_entries.async_update_entry(mobile, data=original)
    await hass.async_block_till_done()
    assert not hass.states.is_state(button, "unavailable")
    hass.services.async_remove("notify", "mobile_app_phone")
    await hass.async_block_till_done()
    assert hass.states.is_state(button, "unavailable")
    hass.services.async_register("notify", "mobile_app_phone", notify)
    await hass.async_block_till_done()
    assert not hass.states.is_state(button, "unavailable")
    assert not calls


async def test_controls_attach_to_existing_device_without_claiming_it(configured):
    hass, config, phone, _ = configured
    controls = await enable_dashboard(hass, config, phone)
    registry = er.async_get(hass)
    for entity_id in controls.values():
        assert registry.async_get(entity_id).device_id == phone.id
        assert hass.states.get(entity_id).name.count("Pixel") == 1
    assert dr.async_get(hass).async_get(phone.id) is phone
    assert len(dr.async_get(hass).devices) == 1
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), config.entry_id)


async def test_silent_route_recovery_uses_local_retry_and_unsubscribes(
    configured, monkeypatch
):
    hass, config, phone, calls = configured
    retries = []
    ready = False

    def track(_hass, fn, interval):
        assert interval.total_seconds() == 60
        retries.append(fn)
        return lambda: retries.remove(fn)

    monkeypatch.setattr(dashboard, "async_track_time_interval", track)
    monkeypatch.setattr(device, "supports_push", lambda *_: ready)
    controls = await enable_dashboard(hass, config, phone)
    assert hass.states.is_state(controls["button"], "unavailable")
    ready = True
    for retry in retries:
        retry(None)
    assert not hass.states.is_state(controls["button"], "unavailable")
    assert not calls
    hass.config_entries.async_update_entry(config, options={CONF_DASHBOARD_DEVICES: []})
    await hass.async_block_till_done()
    assert not retries


async def test_alert_counter_is_opt_in_independent_and_has_no_content(configured):
    hass, config, phone, _ = configured
    hass.config_entries.async_update_entry(config, options={CONF_ALERT_COUNT: True})
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    (sensor,) = er.async_entries_for_config_entry(registry, config.entry_id)
    assert sensor.domain == "sensor"
    assert hass.states.is_state(sensor.entity_id, "0")
    result = await hass.services.async_call(
        DOMAIN,
        "notify_until_acknowledged",
        {
            "device_id": phone.id,
            "title": "Sensitive",
            "message": "Private alert",
            "resume_after_restart": True,
        },
        blocking=True,
        return_response=True,
    )
    await hass.async_block_till_done()
    assert hass.states.is_state(sensor.entity_id, "1")
    assert "Private" not in str(hass.states.get(sensor.entity_id).attributes)
    assert await hass.config_entries.async_reload(config.entry_id)
    await hass.async_block_till_done()
    await hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]._async_ensure_loaded()
    await hass.async_block_till_done()
    assert hass.states.is_state(sensor.entity_id, "1")
    await hass.services.async_call(
        DOMAIN,
        "stop_notify_until_acknowledged",
        {"group_id": result["group_id"]},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.is_state(sensor.entity_id, "0")
    hass.config_entries.async_update_entry(config, options={CONF_ALERT_COUNT: False})
    await hass.async_block_till_done()
    assert not er.async_entries_for_config_entry(registry, config.entry_id)


async def test_diagnostics_omit_private_routes_and_resumable_content(configured):
    hass, config, phone, calls = configured
    await enable_dashboard(hass, config, phone)
    result = await hass.services.async_call(
        DOMAIN,
        "notify_until_acknowledged",
        {
            "device_id": phone.id,
            "title": "Personal title",
            "message": "Private alert",
            "tag": "secret-tag",
            "resume_after_restart": True,
        },
        blocking=True,
        return_response=True,
    )
    token = calls[-1].data["data"]["actions"][0]["action"]
    report = await async_get_config_entry_diagnostics(hass, config)
    serialized = json.dumps(report)
    for private in (
        phone.id,
        config.entry_id,
        phone.name,
        "webhook-phone",
        "mobile_app_phone",
        "Personal title",
        "Private alert",
        "secret-tag",
        result["group_id"],
        result["devices"][0]["session_id"],
        token,
        "example.invalid",
        "push_token",
        "push_url",
    ):
        assert private not in serialized
    assert report["mobile_app"]["status_counts"] == {"ready": 1}
    assert report["dashboard"]["entities"] == 3
    assert report["notifications"]["active_alerts"] == 1
    assert report["notifications"]["store_loaded"]
    assert len(calls) == 1


async def test_device_reenable_reload_preserves_default_alerts(
    configured, monkeypatch, tmp_path
):
    hass, config, phone, calls = configured
    await enable_dashboard(hass, config, phone)
    manager = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    for tag in ("door", "leak"):
        await hass.services.async_call(
            DOMAIN,
            "notify_until_acknowledged",
            {
                "device_id": phone.id,
                "title": "Hidden title",
                "message": "Hidden body",
                "tag": tag,
            },
            blocking=True,
        )
    before = {s.session_id: s.next_due for s in manager.acknowledgements.values()}
    monkeypatch.setattr(config_entries, "RELOAD_AFTER_UPDATE_DELAY", 0.05)
    devices = dr.async_get(hass)
    devices.async_update_device(phone.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    devices.async_update_device(phone.id, disabled_by=None)
    await hass.async_block_till_done()
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()
    after = hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER]
    assert after is not manager
    await after._async_ensure_loaded()
    assert {s.session_id: s.next_due for s in after.acknowledgements.values()} == before
    assert all(
        s.options.message == "Hidden body" for s in after.acknowledgements.values()
    )
    assert len(calls) == 2
    assert "Hidden" not in json.dumps(await after._store.async_load())


async def test_global_stop_button_standalone_and_with_phone(configured):
    hass, config, phone, _ = configured
    registry = er.async_get(hass)
    hass.config_entries.async_update_entry(config, options={CONF_STOP_ALL: True})
    await hass.async_block_till_done()
    (button,) = er.async_entries_for_config_entry(registry, config.entry_id)
    assert button.device_id is None
    for tag in ("water", "door"):
        await hass.services.async_call(
            DOMAIN,
            "notify_until_acknowledged",
            {"device_id": phone.id, "title": "Test", "message": "Test", "tag": tag},
            blocking=True,
        )
    ended = []
    remove = hass.bus.async_listen(f"{DOMAIN}_notification_ended", ended.append)
    await hass.services.async_call(
        "button", "press", {"entity_id": button.entity_id}, blocking=True
    )
    await hass.async_block_till_done()
    remove()
    assert sorted((event.data["tag"], event.data["reason"]) for event in ended) == [
        ("door", "stopped"),
        ("water", "stopped"),
    ]
    assert hass.data[DOMAIN][DATA_NOTIFICATION_MANAGER].alert_count == 0
    for enabled in (True, False):
        hass.config_entries.async_update_entry(
            config, options={CONF_DASHBOARD_DEVICES: [phone.id], CONF_STOP_ALL: enabled}
        )
        await hass.async_block_till_done()
        assert bool(registry.async_get(button.entity_id)) is enabled
