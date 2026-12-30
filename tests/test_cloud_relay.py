"""Verify the real FCM payload transform without contacting a phone or Firebase."""

import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.android_device_control import find_phone, notifications
from custom_components.android_device_control.const import (
    EVENT_NOTIFICATION_ENDED,
    EVENT_NOTIFICATION_RECEIVED,
    NOTIFICATION_CONFIRMATION_KEY,
)
from custom_components.android_device_control.device import AndroidTarget
from custom_components.android_device_control.find_phone import FindPhoneManager
from custom_components.android_device_control.notification_payloads import (
    live_update_payload,
    notification_payload,
    progress_notification_payload,
)
from custom_components.android_device_control.notifications import (
    NotificationManager,
)

from .test_find_phone import options
from .test_notifications import FakeHass, Recorder, ack_options

PHONE = AndroidTarget("phone", "Pixel", "webhook-phone", "mobile_app_pixel")
RELAY = os.environ.get("ADC_RELAY_PATH")


async def _transform(recorder):
    script = """
        const relay = require(process.argv[1]);
        const bodies = JSON.parse(require('fs').readFileSync(0,'utf8'));
        console.log(JSON.stringify(bodies.map(body=>relay.createPayload({body}).payload)));
    """
    node = shutil.which("node")
    assert node
    assert RELAY
    proc = await asyncio.create_subprocess_exec(
        node,
        "-e",
        script,
        str(Path(RELAY).resolve()),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    bodies = [
        {**body, "registration_info": {"webhook_id": target.webhook_id}}
        for target, body in recorder.calls
    ]
    output, _ = await asyncio.wait_for(
        proc.communicate(json.dumps(bodies).encode()), 10
    )
    assert proc.returncode == 0
    return json.loads(output)


@pytest.mark.skipif(not RELAY, reason="Set ADC_RELAY_PATH to the pinned relay as in CI")
async def test_official_cloud_transform_round_trip(monkeypatch):
    """Feed v3 service payloads through the same JS as the upstream relay."""
    hass = FakeHass()
    hass.data["mobile_app"] = {
        "devices": {PHONE.webhook_id: SimpleNamespace(id=PHONE.device_id)}
    }
    recorder = Recorder()
    manager = NotificationManager(hass, recorder.send)
    confirmed = await manager.async_send_confirmed(
        PHONE, notification_payload({"message": "Check"}, urgent=True), None
    )
    group = notifications.ResponseGroup(
        transient=True, deadline=asyncio.get_running_loop().time() + 600
    )
    prompt = await manager.async_prompt(
        PHONE,
        group=group,
        title="Question",
        message="Respond",
        tag=None,
        actions=[{"id": "answer", "title": "Respond"}],
        text_input=True,
        confirm_delivery=True,
    )
    updates = []
    for builder, number in (
        (progress_notification_payload, 0),
        (live_update_payload, 1),
    ):
        body = builder(
            {
                "tag": "same",
                "title": "Upload",
                "message": "Working",
                "indeterminate": False,
                "current": number,
                "maximum": 10,
                "icon": "mdi:upload",
                "data": {"unknown_extra": "ignore"},
            }
        )
        updates.append(await manager.async_send_confirmed(PHONE, body, "same"))
    finder = FindPhoneManager(hass, recorder.send)
    await finder.async_start(PHONE, options(sound_mode="tts", flashlight=True))
    await finder.async_shutdown()
    with monkeypatch.context() as clock:
        now = notifications.time.time()
        clock.setattr(notifications.time, "time", lambda: now)
        await manager.async_start_acknowledgement(
            PHONE, ack_options(repeat_interval=300, snooze_duration=600)
        )
    await manager.async_stop_acknowledgement(PHONE, "door")
    name, ended = hass.bus.fired.pop()
    assert name == EVENT_NOTIFICATION_ENDED
    assert ended["reason"] == "stopped"
    assert ended["tag"] == "door"
    await manager.async_deliver_display(
        PHONE,
        notification_payload(
            {"message": "Custom", "data": {"ttl": 120000}}, urgent=True
        ),
        urgent=True,
    )
    (
        urgent,
        reply,
        progress,
        live,
        wake,
        torch,
        control,
        speech,
        alert,
        clear,
        custom,
    ) = await _transform(recorder)
    _check_delivery(alert, clear, custom, urgent, reply)
    _check_commands(wake, torch, control, speech)
    for result in (urgent, reply):
        data = result["data"]
        assert NOTIFICATION_CONFIRMATION_KEY not in data
        assert data["confirmation"] == "true"
        await manager._async_handle_received(SimpleNamespace(data=data))
    assert [(name, data["session_id"]) for name, data in hass.bus.fired] == [
        (EVENT_NOTIFICATION_RECEIVED, confirmed.session_id),
        (EVENT_NOTIFICATION_RECEIVED, prompt.session_id),
    ]

    assert live["data"]["live_update"] == "true"
    for update in (live, progress, live):
        data = update["data"]
        assert data["tag"] == "same"
        assert data["alert_once"] == "true"
        assert data["notification_icon"] == "mdi:upload"
        assert "unknown_extra" not in data
        await manager._async_handle_received(SimpleNamespace(data=data))
    assert [data["session_id"] for _, data in hass.bus.fired[2:]] == [
        updates[1].session_id,
        updates[0].session_id,
    ]
    assert not manager.confirmations

    # The relay removes the custom stop metadata. The webhook still identifies
    # the correct registration after the in-memory manager is replaced.
    monkeypatch.setattr(find_phone, "resolve_android_targets", lambda *_: [PHONE])
    restarted = FindPhoneManager(hass, recorder.send)
    data = control["data"]
    recorder.calls.clear()
    await restarted._async_handle_notification_action(
        SimpleNamespace(data={**data, "action": data["action_1_key"]})
    )
    assert [body["message"] for _, body in recorder.calls] == ["clear_notification"] * 2
    await manager.async_shutdown()


async def test_cloud_receipts_cannot_cross_sessions_or_devices():
    recorder = Recorder()
    hass = FakeHass()
    manager = NotificationManager(hass, recorder.send)
    one, two = [
        await manager.async_send_confirmed(PHONE, {"message": "Update"}, "same")
        for _ in range(2)
    ]
    remote = recorder.calls[1][1]["data"]["titleLocKey"]
    for invalid in (
        {"tag": "same", "webhook_id": PHONE.webhook_id},
        {"titleLocKey": remote, "webhook_id": "other"},
        {"titleLocKey": remote, NOTIFICATION_CONFIRMATION_KEY: one.session_id},
    ):
        await manager._async_handle_received(SimpleNamespace(data=invalid))
    assert not hass.bus.fired
    for _ in range(2):
        await manager._async_handle_received(
            SimpleNamespace(data={"titleLocKey": remote})
        )
    assert [data["session_id"] for _, data in hass.bus.fired] == [two.session_id]
    assert list(manager.confirmations) == [one.session_id]


def _check_delivery(alert, clear, custom, urgent, reply):
    assert alert["data"]["action_2_title"] == "Remind me in 10 min"
    assert alert["android"] == {"ttl": 300_000, "priority": "high"}
    assert clear["android"] == {"ttl": 86_400_000, "priority": "high"}
    assert custom["android"] == {"ttl": 120_000, "priority": "high"}
    assert urgent["android"] == {"ttl": 3_600_000, "priority": "high"}
    assert 590_000 < reply["android"]["ttl"] <= 600_000
    assert reply["data"]["action_1_behavior"] == "textInput"


def _check_commands(wake, torch, control, speech):
    for result in (wake, torch, control, speech):
        assert result["android"] == {"ttl": 1, "priority": "high"}
    assert "command" not in wake["data"]
