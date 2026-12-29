"""Exercise editor discovery, validation and real automation callbacks."""

import json
import logging
from pathlib import Path

import pytest
import voluptuous as vol
from homeassistant import loader
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import trigger

from custom_components.android_device_control.const import DOMAIN
from custom_components.android_device_control.trigger import async_get_triggers

ROOT = Path("custom_components/android_device_control")


@pytest.fixture
async def automation(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    await trigger.async_setup(hass)
    try:
        yield hass
    finally:
        await hass.async_block_till_done()
        hass.import_executor.shutdown(wait=False)


async def test_editor_descriptions_and_trigger_dispatch(automation):
    hass = automation
    translations = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))[
        "triggers"
    ]
    icons = json.loads((ROOT / "icons.json").read_text(encoding="utf-8"))["triggers"]
    triggers = await async_get_triggers(hass)
    assert triggers.keys() == translations.keys() == icons.keys()
    for name, cls in triggers.items():
        key = f"{DOMAIN}.{name}"
        options = {"device_id": "phone", "tag": "water"}
        if name == "notification_action":
            options["action_id"] = "yes"
        if name == "notification_expired":
            options["reason"] = "attempts_exhausted"
        config = await trigger.async_validate_trigger_config(
            hass, [{"platform": key, "options": options}]
        )
        descriptions = await trigger.async_get_all_descriptions(hass)
        assert (
            descriptions[key]["fields"].keys()
            == translations[name]["fields"].keys()
            == options.keys()
        )
        runs = []
        context = Context()

        async def run(variables, context, runs=runs):
            runs.append((variables["trigger"], context))

        remove = await trigger.async_initialize_triggers(
            hass, config, run, DOMAIN, "trigger test", logging.getLogger(__name__).log
        )
        assert remove
        for field in options:
            hass.bus.async_fire(cls.event_type, {**options, field: "wrong"})
        hass.bus.async_fire(
            cls.event_type,
            {**options, "session_id": "abc", "platform": "override"},
            context=context,
        )
        await hass.async_block_till_done()
        remove()
        hass.bus.async_fire(cls.event_type, options)
        await hass.async_block_till_done()
        ((result, actual_context),) = runs
        assert actual_context is context
        assert result["platform"] == key
        assert result["session_id"] == "abc"
        assert result["device_id"] == "phone"


async def test_trigger_does_not_match_invalid_or_unquoted_action_ids(automation):
    triggers = await async_get_triggers(automation)
    for key, options in (
        ("notification_action", {"action_id": True}),
        ("notification_expired", {"reason": "cancelled"}),
        ("notification_received", {"action_id": "yes"}),
    ):
        with pytest.raises(vol.Invalid):
            await triggers[key].async_validate_config(automation, {"options": options})
