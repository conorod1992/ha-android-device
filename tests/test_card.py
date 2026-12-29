"""Exercise dashboard asset registration and real Find Phone lifecycle signals."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.android_device_control import card
from custom_components.android_device_control.find_phone import (
    async_remove_find_phone_manager,
    get_find_phone_manager,
)

from .test_find_phone import Recorder, options
from .test_homeassistant_lifecycle import PHONE


async def test_card_installs_once_and_reloads_without_duplicate_routes(monkeypatch):
    advertised = set()
    commands = []
    register = AsyncMock()
    hass = SimpleNamespace(
        data={card.frontend.DATA_EXTRA_MODULE_URL: advertised},
        http=SimpleNamespace(async_register_static_paths=register),
    )
    monkeypatch.setattr(
        card.websocket_api,
        "async_register_command",
        lambda _, command: commands.append(command),
    )
    cleanup = []
    entry = SimpleNamespace(async_on_unload=cleanup.append)
    for version in ("3.0.0", "3.1.0"):
        monkeypatch.setattr(
            card,
            "async_get_integration",
            AsyncMock(return_value=SimpleNamespace(version=version)),
        )
        await card.async_setup_card(hass, entry)
        assert advertised == {f"{card.CARD_PATH}?v={version}"}
        cleanup.pop()()
        assert not advertised
    register.assert_awaited_once()
    (asset,) = register.await_args.args[0]
    assert asset.url_path == card.CARD_PATH
    assert asset.path == str(card.CARD_FILE)
    assert not asset.cache_headers
    assert card.CARD_FILE.is_file()
    assert commands == [card.subscribe_status]


@pytest.mark.parametrize("reason", ["stop", "timeout", "unload", "action"])
async def test_card_status_snapshot_and_session_lifecycle(tmp_path, reason):
    hass = HomeAssistant(str(tmp_path))
    recorder = Recorder()
    manager = get_find_phone_manager(hass, recorder.send)
    events = []
    connection = SimpleNamespace(
        subscriptions={},
        send_result=lambda key: events.append((key, "ready")),
        send_event=lambda key, active: events.append((key, active)),
    )

    def subscribe(index, device_id):
        card.subscribe_status(hass, connection, {"id": index, "device_id": device_id})

    try:
        subscribe(1, PHONE.device_id)
        subscribe(2, "other")
        assert events == [(1, "ready"), (1, False), (2, "ready"), (2, False)]
        events.clear()
        session = await manager.async_start(
            PHONE,
            options(
                repeat=False,
                repeat_interval=0.01 if reason == "timeout" else 3600,
                stop_when_unlocked=False,
            ),
        )
        subscribe(3, PHONE.device_id)
        assert events == [(1, True), (3, "ready"), (3, True)]
        connection.subscriptions.pop(1)()
        events.clear()
        if reason == "stop":
            await manager.async_stop(PHONE)
        elif reason == "unload":
            await async_remove_find_phone_manager(hass)
        elif reason == "action":
            action = recorder.calls[-1][1]["data"]["actions"][0]["action"]
            await manager._async_handle_notification_action(
                SimpleNamespace(data={"action": action, "webhook_id": PHONE.webhook_id})
            )
        else:
            await session.task
        assert events == [(3, False)]
        assert not manager.sessions
    finally:
        for remove in connection.subscriptions.values():
            remove()
        await async_remove_find_phone_manager(hass)
        await hass.async_block_till_done()
        hass.import_executor.shutdown(wait=False)
