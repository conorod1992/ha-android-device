"""Tests for Android Mobile App target resolution."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.android_device_control import device as device_module
from custom_components.android_device_control import services

MOBILE_APP_DOMAIN = "mobile_app"
DATA_CONFIG_ENTRIES = "config_entries"


@pytest.fixture
def hass() -> SimpleNamespace:
    phone = SimpleNamespace(id="phone", name="Pixel 9", name_by_user=None)
    services = SimpleNamespace(has_service=Mock(return_value=True))
    return SimpleNamespace(
        data={
            MOBILE_APP_DOMAIN: {
                DATA_CONFIG_ENTRIES: {
                    "webhook-phone": SimpleNamespace(
                        data={
                            "os_name": "Android",
                            "os_version": "14",
                            "app_name": "Home Assistant",
                            "app_version": "2026.7.1-full",
                        }
                    )
                },
                "devices": {"webhook-phone": phone},
                "notify": SimpleNamespace(
                    registered_targets={"mobile_app_pixel_9": "webhook-phone"}
                ),
            }
        },
        services=services,
    )


@pytest.fixture(autouse=True)
def mock_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    phone = SimpleNamespace(id="phone", name="Pixel 9", name_by_user=None)
    registry = SimpleNamespace(
        async_get=lambda device_id: phone if device_id == "phone" else None
    )
    monkeypatch.setattr(device_module.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(
        device_module,
        "webhook_id_from_device_id",
        lambda hass, device_id: "webhook-phone" if device_id == "phone" else None,
    )
    monkeypatch.setattr(device_module, "supports_push", lambda hass, webhook_id: True)
    monkeypatch.setattr(
        device_module,
        "get_notify_service",
        lambda hass, webhook_id: "mobile_app_pixel_9",
    )


def test_resolves_exact_webhook_notify_target(hass: SimpleNamespace) -> None:
    target = device_module.resolve_android_target(hass, "phone")
    assert target.device_id == "phone"
    assert target.webhook_id == "webhook-phone"
    assert target.notify_service == "mobile_app_pixel_9"


def test_rejects_unknown_device(hass: SimpleNamespace) -> None:
    with pytest.raises(ServiceValidationError):
        device_module.resolve_android_target(hass, "missing")


def test_rejects_non_mobile_app_device(
    hass: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        device_module, "webhook_id_from_device_id", lambda hass, device_id: None
    )
    with pytest.raises(ServiceValidationError):
        device_module.resolve_android_target(hass, "phone")


def test_rejects_ios_device(hass: SimpleNamespace) -> None:
    hass.data[MOBILE_APP_DOMAIN][DATA_CONFIG_ENTRIES]["webhook-phone"].data[
        "os_name"
    ] = "iOS"
    with pytest.raises(ServiceValidationError):
        device_module.resolve_android_target(hass, "phone")


def test_rejects_missing_notify_action(hass: SimpleNamespace) -> None:
    hass.services.has_service.return_value = False
    with pytest.raises(ServiceValidationError):
        device_module.resolve_android_target(hass, "phone")


@pytest.mark.parametrize("mobile_data", [None, {}, {DATA_CONFIG_ENTRIES: None}])
def test_missing_mobile_app_runtime_state_is_controlled(
    hass: SimpleNamespace, mobile_data
) -> None:
    if mobile_data is None:
        hass.data.pop(MOBILE_APP_DOMAIN)
    else:
        hass.data[MOBILE_APP_DOMAIN] = mobile_data

    with pytest.raises(ServiceValidationError) as error:
        device_module.resolve_android_target(hass, "phone")

    assert error.value.translation_key == "mobile_app_unavailable"


def test_missing_mobile_app_compatibility_helper_is_controlled(
    hass: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        device_module,
        "webhook_id_from_device_id",
        lambda *_args: (_ for _ in ()).throw(ImportError("helper moved")),
    )

    with pytest.raises(ServiceValidationError) as error:
        device_module.resolve_android_target(hass, "phone")

    assert error.value.translation_key == "mobile_app_unavailable"


def test_deduplicates_multiple_devices(
    hass: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = Mock(return_value=SimpleNamespace(device_id="phone"))
    monkeypatch.setattr(device_module, "resolve_android_target", resolver)
    assert len(device_module.resolve_android_targets(hass, ["phone", "phone"])) == 1
    resolver.assert_called_once_with(hass, "phone")


def test_inspects_ready_android_device(hass: SimpleNamespace) -> None:
    result = device_module.inspect_mobile_app_device(hass, "phone")
    assert result["status"] == "ready"
    assert result["ready"] is True
    assert result["verified"] == {
        "device_exists": True,
        "mobile_app_device": True,
        "registration_exists": True,
        "push_supported": True,
        "notify_target_available": True,
    }
    assert result["metadata"] == {
        "os_name": "Android",
        "os_version": "14",
        "is_android": True,
        "wear_os": False,
        "app_name": "Home Assistant",
        "app_version": "2026.7.1-full",
        "notify_service": "notify.mobile_app_pixel_9",
    }
    assert "Android 13 and newer" in result["compatibility_observations"][0]
    assert result["execution"]["guaranteed"] is False


def test_inspection_returns_structured_result_for_missing_device(
    hass: SimpleNamespace,
) -> None:
    result = device_module.inspect_mobile_app_device(hass, "missing")
    assert result["status"] == "device_not_found"
    assert result["ready"] is False
    assert result["verified"]["device_exists"] is False


def test_inspection_reports_missing_push(
    hass: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(device_module, "supports_push", lambda _hass, _id: False)
    result = device_module.inspect_mobile_app_device(hass, "phone")
    assert result["status"] == "push_unavailable"
    assert result["verified"]["registration_exists"] is True
    assert result["verified"]["push_supported"] is False
    assert "push channel" in result["compatibility_observations"][-1]


def test_discovers_registered_android_devices(hass: SimpleNamespace) -> None:
    devices = device_module.discover_android_devices(hass)
    assert [(item["device_id"], item["device_name"]) for item in devices] == [
        ("phone", "Pixel 9")
    ]


@pytest.mark.parametrize("missing", ["devices", "config_entries", "notify", "app_data"])
def test_diagnostics_tolerate_incomplete_real_mobile_app_state(
    hass, monkeypatch, missing, mobile_app_helpers
):
    for name in ("webhook_id_from_device_id", "supports_push", "get_notify_service"):
        monkeypatch.setattr(device_module, name, getattr(mobile_app_helpers, name))
    mobile = hass.data[MOBILE_APP_DOMAIN]
    entry = mobile[DATA_CONFIG_ENTRIES]["webhook-phone"]
    entry.data["app_data"] = {"push_token": "test", "push_url": "https://example.test"}
    mobile["notify"] = SimpleNamespace(
        registered_targets={"mobile_app_pixel_9": "webhook-phone"}
    )
    if missing == "app_data":
        entry.data.pop(missing)
    else:
        mobile.pop(missing)

    result = device_module.inspect_mobile_app_device(hass, "phone")
    assert not result["ready"]
    assert result["status"] == "mobile_app_unavailable"
    assert isinstance(device_module.discover_android_devices(hass), list)


@pytest.mark.parametrize("mobile", [None, {"devices": None}, {"config_entries": None}])
def test_discovery_tolerates_missing_runtime_containers(hass, mobile):
    hass.data[MOBILE_APP_DOMAIN] = mobile
    assert device_module.discover_android_devices(hass) == []


def test_diagnostics_report_moved_private_helper(hass, monkeypatch):
    def missing_helper(*_args):
        raise ImportError("helper moved")

    monkeypatch.setattr(device_module, "get_notify_service", missing_helper)
    result = device_module.inspect_mobile_app_device(hass, "phone")
    assert result["status"] == "mobile_app_unavailable"
    assert not result["ready"]


async def test_duplicate_and_reassigned_names_use_exact_webhook(
    hass, monkeypatch, mobile_app_helpers
):
    mobile = hass.data[MOBILE_APP_DOMAIN]
    entries = mobile[DATA_CONFIG_ENTRIES]
    entries["webhook-phone"].data.update(
        device_name="Pixel", app_data={"push_websocket_channel": True}
    )
    entries["other"] = SimpleNamespace(data=dict(entries["webhook-phone"].data))
    mobile["devices"]["other"] = SimpleNamespace(
        id="other", name="Pixel", name_by_user=None
    )
    sender = AsyncMock()
    mobile["notify"] = SimpleNamespace(
        registered_targets={"mobile_app_pixel": "other"}, async_send_message=sender
    )
    hass.services.async_call = AsyncMock()
    monkeypatch.setattr(
        device_module, "get_notify_service", mobile_app_helpers.get_notify_service
    )
    report = device_module.inspect_mobile_app_device(hass, "phone")
    assert report["ready"]
    assert "duplicate" in report["compatibility_observations"][-1]
    phone = device_module.resolve_android_target(hass, "phone")
    body = {"message": "test", "data": {"tag": "sample"}}
    await services._async_send(hass, phone, body)
    sender.assert_awaited_once_with(target=["webhook-phone"], **body)
    stale = device_module.AndroidTarget(
        "phone", "Pixel", "webhook-phone", "mobile_app_pixel"
    )
    await services._async_send(hass, stale, body)
    assert sender.await_count == 2
    hass.services.async_call.assert_not_called()
    mobile["devices"].pop("webhook-phone")
    with pytest.raises(ServiceValidationError):
        await services._async_send(hass, stale, body)
    assert sender.await_count == 2


async def test_wear_capabilities_without_guessing_from_display_name(hass):
    meta = hass.data[MOBILE_APP_DOMAIN][DATA_CONFIG_ENTRIES]["webhook-phone"].data
    meta.update(
        app_id="io.homeassistant.companion.android", app_version="2026.10.1 (60001)"
    )
    assert device_module.inspect_mobile_app_device(hass, "phone")["metadata"]["wear_os"]
    phone = device_module.resolve_android_target(hass, "phone")
    hass.services.async_call = AsyncMock()
    for body in (
        {"message": "command_activity"},
        {"message": "question", "data": {"actions": [{}]}},
        {"message": "test", "data": {"confirmation": True}},
    ):
        with pytest.raises(ServiceValidationError) as err:
            await services._async_send(hass, phone, body)
        assert err.value.translation_key == "unsupported_wear_os"
    hass.services.async_call.assert_not_called()
    await services._async_send(
        hass, phone, {"message": "TTS", "data": {"tts_text": "Hello"}}
    )
    await services._async_send(hass, phone, {"message": "Basic notification"})
    assert hass.services.async_call.await_count == 2
    meta.update(device_name="Watch", app_version="2026.10.1-full (60001)")
    assert not device_module.resolve_android_target(hass, "phone").wear_os


@pytest.mark.parametrize("missing", ["devices", "notify", "mobile_app"])
async def test_restored_route_never_falls_back_to_unverified_service(hass, missing):
    old = device_module.resolve_android_target(hass, "phone")
    if missing == "mobile_app":
        del hass.data[missing]
    else:
        del hass.data["mobile_app"][missing]
    hass.services.async_call = AsyncMock()
    with pytest.raises(ServiceValidationError):
        await services._async_send(hass, old, {"message": "private"})
    hass.services.async_call.assert_not_called()
