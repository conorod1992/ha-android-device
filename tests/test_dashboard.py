"""Exercise opt-in entities through Home Assistant's actual platform setup."""

import asyncio
from types import MappingProxyType, SimpleNamespace

import pytest
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame, issue_registry, restore_state, translation

from custom_components.android_device_control import config_flow, device
from custom_components.android_device_control.audio import audio_entity_id
from custom_components.android_device_control.const import (
    CONF_DASHBOARD_DEVICES,
    DATA_NOTIFICATION_MANAGER,
    DOMAIN,
)
from custom_components.android_device_control.device import resolve_android_target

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
    assert form["data_schema"]({}) == {CONF_DASHBOARD_DEVICES: []}
    invalid = await flow.async_step_init({CONF_DASHBOARD_DEVICES: ["watch"]})
    assert invalid["errors"][CONF_DASHBOARD_DEVICES] == "unsupported_device"
    selected = await flow.async_step_init({CONF_DASHBOARD_DEVICES: ["phone"]})
    assert selected["data"] == {CONF_DASHBOARD_DEVICES: ["phone"]}


@pytest.fixture
async def configured(tmp_path, monkeypatch):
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
    # A pip-only HA lacks the optional cloud stack imported by mobile_app.
    # Isolate its three lookups, keeping both registries and platforms real.
    monkeypatch.setattr(
        device,
        "webhook_id_from_device_id",
        lambda _, key: "webhook-phone" if key == phone.id else None,
    )
    monkeypatch.setattr(device, "supports_push", lambda _, key: key == "webhook-phone")
    monkeypatch.setattr(device, "get_notify_service", lambda _, key: "mobile_app_phone")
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
    hass.config_entries.async_update_entry(
        config, options={CONF_DASHBOARD_DEVICES: [phone.id]}
    )
    await hass.async_block_till_done()
    controls = {
        item.domain: item.entity_id
        for item in er.async_entries_for_config_entry(registry, config.entry_id)
    }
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
