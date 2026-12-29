"""Exercise recipient expansion before dispatch, including shared logins."""

from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.core import ServiceCall, State
from homeassistant.exceptions import ServiceValidationError

from custom_components.android_device_control import recipients, services
from custom_components.android_device_control.const import DOMAIN
from custom_components.android_device_control.device import AndroidTarget

from .mobile_app import register_routes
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
        {"area_id": "lounge", "home_only": True},
        {"person_entity_id": "person.bob", "home_only": True},
    ):
        with pytest.raises(ServiceValidationError):
            await send(household, **fields)
    assert len(household.services.calls) == 2


async def test_empty_filters_never_widen_into_a_broadcast(household):
    for key in ("device_id", "person_entity_id", "area_id"):
        with pytest.raises(vol.Invalid):
            await send(household, home_only=True, **{key: []})
    with pytest.raises(vol.Invalid):
        household.services.schemas["find_phone"]({"home_only": True})
    assert not household.services.calls
