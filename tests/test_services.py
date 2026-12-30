"""Tests for action schemas, mappings, dispatch, and failures."""

import asyncio
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.core import ServiceCall, State, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.android_device_control import audio
from custom_components.android_device_control import services as services_module
from custom_components.android_device_control.const import DOMAIN
from custom_components.android_device_control.device import AndroidTarget

from .mobile_app import register_routes


class FakeServices:
    """Minimal action registry used by service tests."""

    def __init__(self) -> None:
        self.handlers = {}
        self.schemas = {}
        self.calls = []
        self.responses = {}
        self.failure: Exception | None = None

    def async_register(
        self,
        domain,
        name,
        handler,
        schema=None,
        supports_response=SupportsResponse.NONE,
    ) -> None:
        self.handlers[name] = handler
        self.schemas[name] = schema
        self.responses[name] = supports_response

    async def async_call(
        self, domain, service, data, *, blocking, context=None
    ) -> None:
        self.calls.append((domain, service, data, blocking))
        if self.failure:
            raise self.failure

    def async_services(self):
        return {DOMAIN: {name: {} for name in self.handlers}}

    def async_remove(self, domain, service) -> None:
        self.handlers.pop(service, None)
        self.schemas.pop(service, None)


class FakeBus:
    """Minimal event listener registry."""

    def __init__(self) -> None:
        self.listeners = []

    def async_listen(self, event_type, listener):
        item = (event_type, listener)
        self.listeners.append(item)
        return lambda: self.listeners.remove(item) if item in self.listeners else None

    def async_fire(self, event_type, data, *, context=None):
        self.last_event = (event_type, data)

    def async_listen_once(self, event_type, listener):
        return self.async_listen(event_type, listener)


@pytest.fixture
async def hass(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    instance = SimpleNamespace(services=FakeServices(), bus=FakeBus(), data={})
    instance.async_create_background_task = lambda coro, name: asyncio.create_task(
        coro, name=name
    )
    target = AndroidTarget("phone", "Pixel 9", "webhook-phone", "mobile_app_pixel_9")
    monkeypatch.setattr(
        services_module, "resolve_android_targets", lambda hass, ids: [target]
    )
    register_routes(instance, target)
    services_module.async_register_services(instance)
    yield instance
    await services_module.async_remove_find_phone_manager(instance)
    await services_module.async_remove_notification_manager(instance)


async def call_action(hass: SimpleNamespace, name: str, data: dict) -> dict:
    validated = hass.services.schemas[name]({"device_id": "phone", **data})
    call = ServiceCall(hass, DOMAIN, name, validated)
    await hass.services.handlers[name](call)
    return hass.services.calls[-1][2]


async def test_normal_and_urgent_notification_services_return_dispatch_status(
    hass: SimpleNamespace,
) -> None:
    normal_data = hass.services.schemas["notify"](
        {
            "device_id": "phone",
            "title": "Door",
            "message": "Opened",
            "tag": "door",
            "sticky": True,
            "timeout": 60,
        }
    )
    normal = await hass.services.handlers["notify"](
        ServiceCall(hass, DOMAIN, "notify", normal_data)
    )
    urgent_data = hass.services.schemas["notify_urgent"](
        {"device_id": "phone", "message": "Water leak"}
    )
    urgent = await hass.services.handlers["notify_urgent"](
        ServiceCall(hass, DOMAIN, "notify_urgent", urgent_data)
    )

    assert normal["devices"][0]["dispatched"] is True
    assert hass.services.calls[-2][2]["data"] == {
        "tag": "door",
        "sticky": "true",
        "timeout": 60,
    }
    assert urgent["devices"][0]["dispatched"] is True
    assert hass.services.calls[-1][2]["data"] == {
        "channel": "Urgent",
        "importance": "high",
        "ttl": 3_600_000,
        "priority": "high",
    }


async def test_multi_device_confirmation_dispatch_uses_unique_tokens(
    monkeypatch: pytest.MonkeyPatch, hass: SimpleNamespace
) -> None:
    first = AndroidTarget("ha-one", "One", "webhook-one", "mobile_app_one")
    second = AndroidTarget("ha-two", "Two", "webhook-two", "mobile_app_two")
    register_routes(hass, first, second)
    monkeypatch.setattr(
        services_module,
        "resolve_android_targets",
        lambda _hass, _ids: [first, second],
    )
    data = hass.services.schemas["notify"](
        {"device_id": ["ha-one", "ha-two"], "message": "Test", "confirm_delivery": True}
    )

    response = await hass.services.handlers["notify"](
        ServiceCall(hass, DOMAIN, "notify", data)
    )

    tokens = [
        call[2]["data"]["android_device_control_session_id"]
        for call in hass.services.calls
    ]
    assert len(set(tokens)) == 2
    assert tokens == [item["session_id"] for item in response["devices"]]


@pytest.mark.parametrize("tag", ["washer", "washing_machine", "job-123", "ABC_123"])
def test_live_update_accepts_canonical_tags(hass: SimpleNamespace, tag: str) -> None:
    validated = hass.services.schemas["notify_live_update"](
        {"device_id": "phone", "title": "Job", "message": "Running", "tag": tag}
    )
    assert validated["tag"] == tag


@pytest.mark.parametrize("tag", ["washing machine", "bad!", "a" * 65, " washer"])
def test_live_update_rejects_invalid_tags(hass: SimpleNamespace, tag: str) -> None:
    with pytest.raises(vol.Invalid, match="1-64 letters"):
        hass.services.schemas["notify_live_update"](
            {"device_id": "phone", "title": "Job", "message": "Running", "tag": tag}
        )


async def test_yes_no_wrapper_uses_shared_prompt_tokens(hass: SimpleNamespace) -> None:
    data = hass.services.schemas["ask_yes_no"](
        {
            "device_id": "phone",
            "title": "Door",
            "message": "Lock it?",
            "yes_label": "Lock",
            "no_label": "Leave open",
        }
    )

    response = await hass.services.handlers["ask_yes_no"](
        ServiceCall(hass, DOMAIN, "ask_yes_no", data)
    )
    actions = hass.services.calls[-1][2]["data"]["actions"]

    assert response["devices"][0]["session_id"]
    assert [action["title"] for action in actions] == ["Lock", "Leave open"]
    assert actions[0]["action"] != actions[1]["action"]


def test_choice_schema_rejects_duplicate_ids_and_too_many_choices(
    hass: SimpleNamespace,
) -> None:
    for choices in (
        [{"id": "home", "title": "Home"}, {"id": "home", "title": "Work"}],
        [{"id": str(index), "title": str(index)} for index in range(4)],
    ):
        with pytest.raises(vol.Invalid):
            hass.services.schemas["ask_choice"](
                {
                    "device_id": "phone",
                    "title": "Where?",
                    "message": "Choose",
                    "choices": choices,
                }
            )


async def test_friendly_choice_fields_and_ask_text(hass: SimpleNamespace) -> None:
    choice = await call_action(
        hass,
        "ask_choice",
        {
            "title": "Where?",
            "message": "Choose",
            "choice_1_label": "Home",
            "choice_1_id": "home",
            "choice_2_label": "Work",
            "choice_2_id": "work",
            "require_unlock": True,
        },
    )
    assert [item["title"] for item in choice["data"]["actions"]] == ["Home", "Work"]
    assert all(item["authenticationRequired"] for item in choice["data"]["actions"])

    text = await call_action(
        hass,
        "ask_text",
        {"title": "Name", "message": "Your name?", "reply_label": "Answer"},
    )
    assert text["data"]["actions"][0]["title"] == "Answer"
    assert text["data"]["actions"][0]["behavior"] == "textInput"


async def test_legacy_choices_take_precedence_over_friendly_fields(
    hass: SimpleNamespace,
) -> None:
    outgoing = await call_action(
        hass,
        "ask_choice",
        {
            "title": "Where?",
            "message": "Choose",
            "choices": [{"id": "legacy", "title": "Legacy"}],
            "choice_1_label": "Friendly",
            "choice_1_id": "friendly",
        },
    )
    assert outgoing["data"]["actions"][0]["title"] == "Legacy"


@pytest.mark.parametrize(
    ("service", "field", "value", "command"),
    [
        ("set_ble_advertise_mode", "mode", "balanced", "ble_set_advertise_mode"),
        ("set_ble_transmit_power", "power", "high", "ble_set_transmit_power"),
        ("set_ble_uuid", "uuid", "1234", "ble_set_uuid"),
        ("set_ble_major", "major", 12, "ble_set_major"),
        ("set_ble_minor", "minor", 34, "ble_set_minor"),
        ("set_ble_measured_power", "measured_power", -59, "ble_set_measured_power"),
    ],
)
async def test_dedicated_ble_actions_match_generic_command(
    hass: SimpleNamespace, service: str, field: str, value, command: str
) -> None:
    outgoing = await call_action(hass, service, {field: value})
    assert outgoing["message"] == "command_ble_transmitter"
    assert outgoing["data"]["command"] == command


@pytest.mark.parametrize(
    ("service", "data", "expected"),
    [
        (
            "set_ringer_mode",
            {"mode": "vibrate"},
            {"message": "command_ringer_mode", "data": {"command": "vibrate"}},
        ),
        (
            "set_volume",
            {"stream": "media", "level": 10},
            {
                "message": "command_volume_level",
                "data": {"media_stream": "music_stream", "command": 10},
            },
        ),
        (
            "set_do_not_disturb",
            {"mode": "priority_only"},
            {"message": "command_dnd", "data": {"command": "priority_only"}},
        ),
        (
            "media_control",
            {"media_command": "pause", "package_name": "com.spotify.music"},
            {
                "message": "command_media",
                "data": {
                    "media_command": "pause",
                    "media_package_name": "com.spotify.music",
                },
            },
        ),
        ("stop_tts", {}, {"message": "command_stop_tts"}),
        (
            "turn_screen_on",
            {"keep_screen_on": True},
            {"message": "command_screen_on", "data": {"command": "keep_screen_on"}},
        ),
        (
            "set_screen_brightness",
            {"level": 200},
            {"message": "command_screen_brightness_level", "data": {"command": 200}},
        ),
        (
            "speak",
            {"message": "Laundry finished", "playback_mode": "alarm"},
            {
                "message": "TTS",
                "data": {
                    "tts_text": "Laundry finished",
                    "media_stream": "alarm_stream",
                },
            },
        ),
        (
            "set_auto_brightness",
            {"enabled": True},
            {
                "message": "command_auto_screen_brightness",
                "data": {"command": "turn_on"},
            },
        ),
        (
            "set_screen_timeout",
            {"duration": {"seconds": 30}},
            {"message": "command_screen_off_timeout", "data": {"command": 30000}},
        ),
        (
            "open_webview",
            {"path": "entityId:sun.sun"},
            {"message": "command_webview", "data": {"command": "entityId:sun.sun"}},
        ),
        (
            "open_entity",
            {"entity_id": "light.kitchen"},
            {
                "message": "command_webview",
                "data": {"command": "entityId:light.kitchen"},
            },
        ),
        (
            "set_flashlight",
            {"enabled": False},
            {"message": "command_flashlight", "data": {"command": "turn_off"}},
        ),
        (
            "set_bluetooth",
            {"enabled": True},
            {"message": "command_bluetooth", "data": {"command": "turn_on"}},
        ),
        (
            "set_ble_transmitter",
            {"enabled": True},
            {"message": "command_ble_transmitter", "data": {"command": "turn_on"}},
        ),
        (
            "configure_ble_transmitter",
            {"setting": "advertise_mode", "value": "balanced"},
            {
                "message": "command_ble_transmitter",
                "data": {
                    "command": "ble_set_advertise_mode",
                    "ble_advertise": "ble_advertise_balanced",
                },
            },
        ),
        (
            "set_beacon_monitor",
            {"enabled": True},
            {"message": "command_beacon_monitor", "data": {"command": "turn_on"}},
        ),
        ("request_location_update", {}, {"message": "request_location_update"}),
        ("update_sensors", {}, {"message": "command_update_sensors"}),
        (
            "set_high_accuracy_mode",
            {"mode": "force_on"},
            {"message": "command_high_accuracy_mode", "data": {"command": "force_on"}},
        ),
        (
            "set_high_accuracy_interval",
            {"interval": 60},
            {
                "message": "command_high_accuracy_mode",
                "data": {
                    "command": "high_accuracy_set_update_interval",
                    "high_accuracy_update_interval": 60,
                },
            },
        ),
        (
            "launch_app",
            {"package_name": "com.example"},
            {"message": "command_launch_app", "data": {"package_name": "com.example"}},
        ),
        (
            "launch_app",
            {"app": "com.spotify.music"},
            {
                "message": "command_launch_app",
                "data": {"package_name": "com.spotify.music"},
            },
        ),
        (
            "set_alarm",
            {
                "alarm_time": "07:30:00",
                "skip_ui": True,
                "clock_app": "google_clock",
            },
            {
                "message": "command_activity",
                "data": {
                    "intent_action": "android.intent.action.SET_ALARM",
                    "intent_extras": (
                        "android.intent.extra.alarm.HOUR:7,"
                        "android.intent.extra.alarm.MINUTES:30,"
                        "android.intent.extra.alarm.SKIP_UI:true"
                    ),
                    "intent_package_name": "com.google.android.deskclock",
                },
            },
        ),
        (
            "dismiss_alarm",
            {"alarm": "next"},
            {
                "message": "command_activity",
                "data": {
                    "intent_action": "android.intent.action.DISMISS_ALARM",
                    "intent_extras": (
                        "android.intent.extra.alarm.SEARCH_MODE:android.next"
                    ),
                },
            },
        ),
        (
            "snooze_alarm",
            {"duration": {"minutes": 10}},
            {
                "message": "command_activity",
                "data": {
                    "intent_action": "android.intent.action.SNOOZE_ALARM",
                    "intent_extras": ("android.intent.extra.alarm.SNOOZE_DURATION:10"),
                },
            },
        ),
        (
            "show_alarms",
            {},
            {
                "message": "command_activity",
                "data": {"intent_action": "android.intent.action.SHOW_ALARMS"},
            },
        ),
        (
            "set_timer",
            {"duration": {"minutes": 5}},
            {
                "message": "command_activity",
                "data": {
                    "intent_action": "android.intent.action.SET_TIMER",
                    "intent_extras": (
                        "android.intent.extra.alarm.LENGTH:300,"
                        "android.intent.extra.alarm.SKIP_UI:false"
                    ),
                },
            },
        ),
        (
            "dismiss_expired_timers",
            {},
            {
                "message": "command_activity",
                "data": {"intent_action": "android.intent.action.DISMISS_TIMER"},
            },
        ),
        (
            "show_timers",
            {},
            {
                "message": "command_activity",
                "data": {"intent_action": "android.intent.action.SHOW_TIMERS"},
            },
        ),
        (
            "launch_activity",
            {"intent_action": "android.intent.action.VIEW", "uri": "geo:0,0"},
            {
                "message": "command_activity",
                "data": {
                    "intent_action": "android.intent.action.VIEW",
                    "intent_uri": "geo:0,0",
                },
            },
        ),
        (
            "set_app_lock",
            {"app_lock_enabled": True, "app_lock_timeout": 60},
            {
                "message": "command_app_lock",
                "data": {"app_lock_enabled": True, "app_lock_timeout": 60},
            },
        ),
        (
            "set_wake_word_detection",
            {"enabled": True},
            {"message": "command_wake_word_detection", "data": {"command": "turn_on"}},
        ),
        (
            "set_persistent_connection",
            {"mode": "home_wifi"},
            {
                "message": "command_persistent_connection",
                "data": {"persistent": "home_wifi"},
            },
        ),
        (
            "send_broadcast_intent",
            {"intent_action": "example.ACTION", "package_name": "com.example"},
            {
                "message": "command_broadcast_intent",
                "data": {
                    "intent_action": "example.ACTION",
                    "intent_package_name": "com.example",
                },
            },
        ),
        (
            "clear_notification",
            {"tag": "alarm"},
            {
                "message": "clear_notification",
                "data": {"tag": "alarm", "priority": "high", "ttl": 86_400_000},
            },
        ),
        (
            "remove_notification_channel",
            {"channel": "Motion"},
            {"message": "remove_channel", "data": {"channel": "Motion"}},
        ),
        (
            "send_command",
            {"command": "command_future", "data": {"answer": 42}},
            {"message": "command_future", "data": {"answer": 42}},
        ),
    ],
)
async def test_every_action_payload(
    hass: SimpleNamespace, service: str, data: dict, expected: dict
) -> None:
    outgoing = await call_action(hass, service, data)
    if expected["message"] == "TTS":
        expected["data"].update(priority="high", ttl=1)
    if expected["message"].startswith("command_") and service not in {
        "update_sensors",
        "set_high_accuracy_mode",
        "set_high_accuracy_interval",
        "set_ble_transmitter",
        "configure_ble_transmitter",
        "set_beacon_monitor",
        "set_persistent_connection",
    }:
        expected.setdefault("data", {})["priority"] = "high"
        if service in {"turn_screen_on", "stop_tts", "media_control"}:
            expected["data"]["ttl"] = 1
    assert {key: outgoing[key] for key in expected} == expected
    assert outgoing["target"] == ["webhook-phone"]


def test_numeric_bounds(hass: SimpleNamespace) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["set_screen_brightness"](
            {"device_id": "phone", "brightness": 101}
        )
    with pytest.raises(vol.Invalid):
        hass.services.schemas["set_high_accuracy_interval"](
            {"device_id": "phone", "interval": 4}
        )


@pytest.mark.parametrize(
    ("percentage", "raw"),
    [(0, 0), (1, 3), (50, 128), (99, 252), (100, 255)],
)
async def test_screen_brightness_percentage_rounding(
    hass: SimpleNamespace, percentage: int, raw: int
) -> None:
    outgoing = await call_action(
        hass, "set_screen_brightness", {"brightness": percentage}
    )
    assert outgoing["data"]["command"] == raw


def test_screen_brightness_keeps_legacy_raw_level(hass: SimpleNamespace) -> None:
    validated = hass.services.schemas["set_screen_brightness"](
        {"device_id": "phone", "level": 200}
    )
    assert validated["level"] == 200


def test_screen_brightness_rejects_percentage_and_raw_together(
    hass: SimpleNamespace,
) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["set_screen_brightness"](
            {"device_id": "phone", "brightness": 50, "level": 128}
        )
    with pytest.raises(vol.Invalid):
        hass.services.schemas["set_screen_brightness"]({"device_id": "phone"})


@pytest.mark.parametrize(
    ("mode", "expected_data"),
    [
        ("normal", {"tts_text": "Hello"}),
        ("alarm", {"tts_text": "Hello", "media_stream": "alarm_stream"}),
        (
            "alarm_max",
            {"tts_text": "Hello", "media_stream": "alarm_stream_max"},
        ),
    ],
)
async def test_speak_payload_and_dispatch(
    hass: SimpleNamespace, mode: str, expected_data: dict
) -> None:
    outgoing = await call_action(
        hass, "speak", {"message": "Hello", "playback_mode": mode}
    )
    assert outgoing == {
        "message": "TTS",
        "data": {**expected_data, "priority": "high", "ttl": 1},
        "target": ["webhook-phone"],
    }


def test_speak_requires_text(hass: SimpleNamespace) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["speak"]({"device_id": "phone", "message": "   "})


async def test_check_device_returns_response_data(
    monkeypatch: pytest.MonkeyPatch, hass: SimpleNamespace
) -> None:
    expected = {"device_id": "phone", "ready": True}
    monkeypatch.setattr(
        services_module, "inspect_mobile_app_device", lambda _hass, _id: expected
    )
    validated = hass.services.schemas["check_device"]({"device_id": "phone"})
    response = await hass.services.handlers["check_device"](
        ServiceCall(hass, DOMAIN, "check_device", validated, return_response=True)
    )
    assert response == expected
    assert hass.services.responses["check_device"] is SupportsResponse.ONLY
    assert hass.services.calls == []


@pytest.mark.parametrize("package_name", ["", "spotify", "com.example-app", "a..b"])
def test_launch_app_rejects_invalid_package_ids(
    hass: SimpleNamespace, package_name: str
) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["launch_app"](
            {
                "device_id": "phone",
                "app": "custom",
                "package_name": package_name,
            }
        )


async def test_underlying_notify_failure_is_reported(hass: SimpleNamespace) -> None:
    hass.services.failure = HomeAssistantError("transport failed")
    with pytest.raises(HomeAssistantError):
        await call_action(hass, "set_ringer_mode", {"mode": "normal"})


async def test_all_targets_are_resolved_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, hass: SimpleNamespace
) -> None:
    monkeypatch.setattr(
        services_module,
        "resolve_android_targets",
        lambda hass, ids: (_ for _ in ()).throw(HomeAssistantError("bad target")),
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.handlers["stop_tts"](
            ServiceCall(hass, DOMAIN, "stop_tts", {"device_id": ["phone", "bad"]})
        )
    assert hass.services.calls == []


async def test_stale_target_does_not_block_valid_target(
    monkeypatch: pytest.MonkeyPatch, hass: SimpleNamespace
) -> None:
    target = AndroidTarget("phone", "Pixel 9", "webhook-phone", "mobile_app_pixel_9")

    def resolve(_hass, ids):
        if ids == ["stale"]:
            raise HomeAssistantError("stale target")
        return [target]

    monkeypatch.setattr(services_module, "resolve_android_targets", resolve)

    await hass.services.handlers["stop_tts"](
        ServiceCall(hass, DOMAIN, "stop_tts", {"device_id": ["stale", "phone"]})
    )

    assert [call[2]["target"] for call in hass.services.calls] == [["webhook-phone"]]


async def test_find_phone_defaults_to_immediate_ringtone_notification(
    hass: SimpleNamespace,
) -> None:
    validated = hass.services.schemas["find_phone"]({"device_id": "phone"})
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    assert [call[2]["message"] for call in hass.services.calls] == [
        "command_screen_on",
        "Finding phone",
    ]
    assert hass.services.calls[0][2] == {
        "message": "command_screen_on",
        "data": {"priority": "high", "ttl": 1},
        "target": ["webhook-phone"],
    }
    ringtone = hass.services.calls[-1][2]
    assert ringtone["title"] == "Find Phone"
    assert {
        key: ringtone["data"][key] for key in ("ttl", "priority", "channel", "tag")
    } == {
        "ttl": 1,
        "priority": "high",
        "channel": "alarm_stream",
        "tag": "android_device_control_find_phone",
    }
    assert ringtone["data"]["actions"][0]["title"] == "Stop ringing"
    assert "alert_once" not in ringtone["data"]


async def test_find_phone_explicit_ringtone_matches_default(
    hass: SimpleNamespace,
) -> None:
    validated = hass.services.schemas["find_phone"](
        {
            "device_id": "phone",
            "sound_mode": "ringtone",
            "message": "Ignored in ringtone mode",
        }
    )
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    assert hass.services.calls[-1][2]["message"] == "Finding phone"
    assert hass.services.calls[-1][2]["data"]["channel"] == "alarm_stream"


@pytest.mark.parametrize("message", ["Finding phone", "Find café: now, please"])
async def test_find_phone_tts_default_and_custom_message(
    hass: SimpleNamespace, message: str
) -> None:
    data = {"device_id": "phone", "sound_mode": "tts"}
    if message != "Finding phone":
        data["message"] = message
    validated = hass.services.schemas["find_phone"](data)
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    assert hass.services.calls[-1][2] == {
        "message": "TTS",
        "data": {
            "tts_text": message,
            "priority": "high",
            "ttl": 1,
            "media_stream": "alarm_stream_max",
        },
        "target": ["webhook-phone"],
    }


async def test_find_phone_optional_flashlight_is_ordered(hass: SimpleNamespace) -> None:
    validated = hass.services.schemas["find_phone"](
        {
            "device_id": "phone",
            "wake_screen": False,
            "flashlight": True,
            "sound_mode": "tts",
            "message": "Find me",
            "show_stop_action": False,
        }
    )
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    assert [call[2]["message"] for call in hass.services.calls] == [
        "command_flashlight",
        "TTS",
    ]


async def test_find_phone_stable_tag_still_alerts_each_call(
    hass: SimpleNamespace,
) -> None:
    for _ in range(2):
        validated = hass.services.schemas["find_phone"]({"device_id": "phone"})
        await hass.services.handlers["find_phone"](
            ServiceCall(hass, DOMAIN, "find_phone", validated)
        )
    ringtone_calls = [
        call[2] for call in hass.services.calls if call[2]["message"] == "Finding phone"
    ]
    assert len(ringtone_calls) == 2
    assert {call["data"]["tag"] for call in ringtone_calls} == {
        "android_device_control_find_phone"
    }
    assert all("alert_once" not in call["data"] for call in ringtone_calls)


async def test_find_phone_dispatches_to_each_device_independently(
    monkeypatch: pytest.MonkeyPatch, hass: SimpleNamespace
) -> None:
    second = AndroidTarget(
        "tablet", "Pixel Tablet", "webhook-tablet", "mobile_app_pixel_tablet"
    )
    first = AndroidTarget("phone", "Pixel 9", "webhook-phone", "mobile_app_pixel_9")
    register_routes(hass, first, second)
    monkeypatch.setattr(
        services_module, "resolve_android_targets", lambda _hass, _ids: [first, second]
    )
    validated = hass.services.schemas["find_phone"](
        {"device_id": ["phone", "tablet"], "wake_screen": False}
    )
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    assert [call[2]["target"] for call in hass.services.calls] == [
        ["webhook-phone"],
        ["webhook-tablet"],
    ]


def test_find_phone_rejects_invalid_sound_mode(hass: SimpleNamespace) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["find_phone"](
            {"device_id": "phone", "sound_mode": "loop_forever"}
        )


def test_find_phone_repeat_defaults_and_legacy_yaml(hass: SimpleNamespace) -> None:
    validated = hass.services.schemas["find_phone"]({"device_id": "phone"})
    assert validated["repeat"] is True
    assert validated["max_attempts"] == 10
    assert validated["repeat_interval"].total_seconds() == 15
    assert validated["show_stop_action"] is True
    assert validated["stop_when_unlocked"] is True


@pytest.mark.parametrize("max_attempts", [0, 101])
def test_find_phone_rejects_attempt_bounds(
    hass: SimpleNamespace, max_attempts: int
) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["find_phone"](
            {"device_id": "phone", "max_attempts": max_attempts}
        )


@pytest.mark.parametrize(
    "repeat_interval",
    [{"seconds": 2}, {"minutes": 10, "seconds": 1}],
)
def test_find_phone_rejects_interval_bounds(
    hass: SimpleNamespace, repeat_interval: dict
) -> None:
    with pytest.raises(vol.Invalid):
        hass.services.schemas["find_phone"](
            {"device_id": "phone", "repeat_interval": repeat_interval}
        )


async def test_find_phone_repeat_false_sends_exactly_one_sound(
    hass: SimpleNamespace,
) -> None:
    validated = hass.services.schemas["find_phone"](
        {"device_id": "phone", "repeat": False}
    )
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    assert (
        sum(call[2]["message"] == "Finding phone" for call in hass.services.calls) == 1
    )


async def test_stop_find_phone_without_session_is_conservative(
    hass: SimpleNamespace,
) -> None:
    validated = hass.services.schemas["stop_find_phone"]({"device_id": "phone"})
    await hass.services.handlers["stop_find_phone"](
        ServiceCall(hass, DOMAIN, "stop_find_phone", validated)
    )
    assert [call[2]["message"] for call in hass.services.calls] == [
        "clear_notification",
        "clear_notification",
    ]
    assert {call[2]["data"]["tag"] for call in hass.services.calls} == {
        "android_device_control_find_phone",
        "find_phone",
    }


async def test_stop_find_phone_can_explicitly_clean_flashlight_after_restart(
    hass: SimpleNamespace,
) -> None:
    validated = hass.services.schemas["stop_find_phone"](
        {"device_id": "phone", "turn_off_flashlight": True}
    )
    await hass.services.handlers["stop_find_phone"](
        ServiceCall(hass, DOMAIN, "stop_find_phone", validated)
    )
    assert [call[2]["message"] for call in hass.services.calls] == [
        "clear_notification",
        "clear_notification",
        "command_flashlight",
    ]
    assert hass.services.calls[-1][2]["data"]["command"] == "turn_off"


async def test_stop_find_phone_is_idempotent(hass: SimpleNamespace) -> None:
    validated = hass.services.schemas["stop_find_phone"]({"device_id": "phone"})
    call = ServiceCall(hass, DOMAIN, "stop_find_phone", validated)

    await hass.services.handlers["stop_find_phone"](call)
    await hass.services.handlers["stop_find_phone"](call)

    assert [call[2]["message"] for call in hass.services.calls] == [
        "clear_notification",
        "clear_notification",
        "clear_notification",
        "clear_notification",
    ]


async def test_unregister_cancels_find_phone_and_removes_listeners_and_services(
    hass: SimpleNamespace,
) -> None:
    validated = hass.services.schemas["find_phone"]({"device_id": "phone"})
    await hass.services.handlers["find_phone"](
        ServiceCall(hass, DOMAIN, "find_phone", validated)
    )
    manager = hass.data[DOMAIN][services_module.DATA_FIND_PHONE_MANAGER]
    session = manager.sessions["phone"]

    await services_module.async_unregister_services(hass)

    assert session.task.cancelled()
    assert hass.bus.listeners == []
    assert hass.services.handlers == {}
    assert DOMAIN not in hass.data


async def test_find_phone_total_transport_failure_raises(
    hass: SimpleNamespace,
) -> None:
    hass.services.failure = HomeAssistantError("transport failed")
    validated = hass.services.schemas["find_phone"]({"device_id": "phone"})
    with pytest.raises(HomeAssistantError):
        await hass.services.handlers["find_phone"](
            ServiceCall(hass, DOMAIN, "find_phone", validated)
        )
    manager = hass.data[DOMAIN][services_module.DATA_FIND_PHONE_MANAGER]
    assert manager.sessions == {}
    assert [call[2]["message"] for call in hass.services.calls] == [
        "command_screen_on",
        "Finding phone",
    ]


async def test_wake_only_unless_preference_explicit(hass):
    for options, expected in (
        ({}, None),
        ({"keep_screen_on": True}, "keep_screen_on"),
        ({"keep_screen_on": False}, "reset"),
    ):
        result = await call_action(hass, "turn_screen_on", options)
        assert result.get("data", {}).get("command") == expected


@pytest.mark.parametrize("duration", ["00:10:00", 600, {"minutes": 10}])
async def test_normal_durations(hass, duration):
    result = await call_action(hass, "set_timer", {"duration": duration})
    assert "LENGTH:600," in result["data"]["intent_extras"]
    for service in ("find_phone", "notify_until_acknowledged"):
        data = {"device_id": "phone", "repeat_interval": duration}
        if service.startswith("notify"):
            data.update(title="Alert", message="Alarm")
        assert (
            hass.services.schemas[service](data)["repeat_interval"].total_seconds()
            == 600
        )


def test_removed_and_unsupported_actions(hass):
    assert not any(name.startswith("kiosk_") for name in hass.services.handlers)
    broadcast = hass.services.schemas["send_broadcast_intent"]
    for extra in (
        {},
        {"package_name": "example.app", "uri": "app://path"},
        {"package_name": "example.app", "mime_type": "text/plain"},
    ):
        with pytest.raises(vol.Invalid):
            broadcast({"device_id": "phone", "intent_action": "test", **extra})
    for value in (False, True):
        for service, action in (
            ("prompt", {"actions": [{"id": value, "title": "Test"}]}),
            ("ask_choice", {"choice_1_id": value}),
        ):
            with pytest.raises(vol.Invalid, match="Quote action IDs"):
                hass.services.schemas[service](
                    {"device_id": "phone", "title": "Test", "message": "Test", **action}
                )


@pytest.mark.parametrize("service", ["notify_progress", "notify_live_update"])
async def test_stable_notifications_alert_only_once_by_default(hass, service):
    args = {
        "title": "File",
        "message": "Copying",
        "tag": "copy",
        "current": 1,
        "maximum": 2,
    }
    assert (await call_action(hass, service, args))["data"]["alert_once"] is True
    args["alert_once"] = False
    assert (await call_action(hass, service, args))["data"]["alert_once"] is False


@pytest.mark.parametrize("service", ["notify", "notify_urgent", "ask_yes_no"])
async def test_extra_notification_options(hass, service):
    body = await call_action(
        hass,
        service,
        {
            "title": "Test",
            "message": "Hello",
            "tag": "tag",
            "click_action": "/lovelace/0",
            "color": "#000000",
            "icon": "mdi:home",
            "group": "test",
            "persistent": True,
            "countdown": "00:10:00",
            "data": {"visibility": "private", "color": "red"},
        },
    )
    data = body["data"]
    assert (
        data.items()
        >= {
            "clickAction": "/lovelace/0",
            "notification_icon": "mdi:home",
            "group": "test",
            "persistent": True,
            "chronometer": True,
            "when": 600,
            "when_relative": True,
            "visibility": "private",
            "color": "#000000",
        }.items()
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"importance": "low"},
        {"importance": "min", "channel": "General"},
        {"data": {"importance": "low"}},
        {"persistent": True},
        {"when": 100, "countdown": "00:10:00"},
        {"chronometer": True},
        {"data": {"actions": []}},
        {"data": {"titleLocKey": "abc"}},
        {"data": {"confirmation": True}},
        {"data": {"android_device_control_session_id": "xyz"}},
        {"data": {"action_1_key": "a"}},
        {"data": {"tag": "other"}},
        {"data": {"webhook_id": "other"}},
    ],
)
async def test_reserved_and_unsafe_presentation_fields(hass, fields):
    with pytest.raises(HomeAssistantError):
        await call_action(hass, "notify", {"message": "Test", **fields})
    assert not hass.services.calls


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"percentage": 101},
        {"percentage": True},
        {"percentage": -1},
        {"percentage": 10.2},
        {"percentage": 50, "level": 4},
    ],
)
async def test_set_volume_requires_exactly_one_valid_unit(hass, fields):
    with pytest.raises(vol.Invalid):
        hass.services.schemas["set_volume"](
            {"stream": "call", "device_id": "phone", **fields}
        )


@pytest.mark.parametrize(
    ("level", "low", "high"),
    [
        ("unavailable", 0, 10),
        ("unknown", 0, 10),
        ("1", 0, None),
        ("1", True, 4),
        ("1", 1, 1),
        ("0", 1, 4),
        ("11", 0, 10),
        ("1", 1, "inf"),
        ("2", 1, 4.5),
    ],
)
def test_malformed_volume_sensor_data_cannot_guess_bounds(level, low, high):
    assert (
        audio.read_volume(State("sensor.audio", level, {"min": low, "max": high}))
        is None
    )


async def test_missing_volume_sensor_explains_absolute_alternative(hass, monkeypatch):
    monkeypatch.setattr(
        audio.er,
        "async_get",
        lambda _hass: SimpleNamespace(async_get_entity_id=lambda *_: None),
    )
    with pytest.raises(ServiceValidationError) as err:
        await call_action(hass, "set_volume", {"stream": "media", "percentage": 50})
    assert err.value.translation_key == "volume_sensor_unavailable"
    assert not hass.services.calls


@pytest.mark.parametrize(
    ("service", "extra"),
    [
        ("notify", {}),
        ("notify_urgent", {}),
        ("notify_image", {"image": "/local/photo.png"}),
        ("notify_progress", {"tag": "build", "indeterminate": True}),
        ("notify_live_update", {"tag": "build"}),
        ("prompt", {"actions": [{"id": "ok", "title": "OK"}]}),
        ("ask_yes_no", {}),
        ("ask_text", {}),
        ("ask_choice", {"choices": [{"id": "ok", "title": "OK"}]}),
        ("ask_and_wait", {}),
        ("notify_until_acknowledged", {}),
    ],
)
def test_display_actions_reject_only_exact_command_messages(hass, service, extra):
    schema = hass.services.schemas[service]
    fields = {"device_id": "phone", "title": "Status", **extra}
    for message in (
        "  command_screen_on  ",
        "request_location_update",
        "TTS",
        "command_stop_tts",
        "command_update_sensors",
    ):
        with pytest.raises(vol.Invalid, match="reserved Companion command"):
            schema({**fields, "message": message})
    for message in (
        "command_screen_on failed",
        "Status: remove_channel",
        "tts",
        "command_failed",
    ):
        assert schema({**fields, "message": message})["message"] == message


async def test_intentional_commands_and_spoken_text_still_work(hass):
    result = await call_action(hass, "send_command", {"command": "command_screen_on"})
    assert result["message"] == "command_screen_on"
    result = await call_action(hass, "speak", {"message": "clear_notification"})
    assert result["message"] == "TTS"
    assert result["data"]["tts_text"] == "clear_notification"


@pytest.mark.parametrize("service", ["notify", "notify_urgent"])
@pytest.mark.parametrize(
    ("extra", "ttl"),
    [
        ({"expires_after": "00:10:00"}, 600_000),
        ({"expires_after": {"days": 28}}, 2_419_200_000),
        ({"data": {"ttl": 42000}}, 42000),
        ({"data": {"ttl": 0}}, 1),
    ],
)
async def test_offline_delivery_windows(hass, service, extra, ttl):
    body = await call_action(hass, service, {"message": "Offline", **extra})
    assert body["data"]["ttl"] == ttl


@pytest.mark.parametrize(
    "extra",
    [
        {"expires_after": 0.1},
        {"expires_after": {"days": 29}},
        {"expires_after": 60, "data": {"ttl": 100}},
        {"data": {"ttl": True}},
        {"data": {"ttl": -2}},
        {"data": {"ttl": 2_419_200_001}},
    ],
)
async def test_invalid_offline_delivery(hass, extra):
    with pytest.raises((vol.Invalid, ServiceValidationError)):
        await call_action(hass, "notify_urgent", {"message": "Offline", **extra})
    assert not hass.services.calls


@pytest.mark.parametrize(
    "extra",
    [
        {"snooze_duration": 60, "max_attempts": 1},
        {"snooze_label": "Later"},
        {"snooze_duration": 59},
        {"snooze_duration": 3601},
    ],
)
async def test_reject_snooze_without_a_usable_reminder(hass, extra):
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await call_action(
            hass, "notify_until_acknowledged", {"message": "M", "title": "T", **extra}
        )
    assert not hass.services.calls


@pytest.mark.parametrize("window", [0.2, 86401, True])
async def test_alert_window_cannot_outlive_a_button(hass, window):
    with pytest.raises(vol.Invalid):
        await call_action(
            hass,
            "notify_until_acknowledged",
            {"message": "Leak", "title": "Kitchen", "expires_after": window},
        )
    assert not hass.services.calls


@pytest.mark.parametrize(
    ("attempts", "window", "ttl"),
    [(2, "00:00:30", 30_000), (1, {"hours": 3}, 10_800_000)],
)
async def test_alert_offline_delivery_window(hass, attempts, window, ttl):
    body = await call_action(
        hass,
        "notify_until_acknowledged",
        {
            "message": "Leak",
            "title": "Kitchen",
            "max_attempts": attempts,
            "expires_after": window,
        },
    )
    assert body["data"]["ttl"] == ttl
    assert body["data"]["priority"] == "high"
