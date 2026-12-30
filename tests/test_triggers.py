"""Exercise editor discovery, validation and real automation callbacks."""

import json
import logging
from pathlib import Path

import pytest
import voluptuous as vol
from homeassistant import loader
from homeassistant.components.blueprint import (
    BLUEPRINT_SCHEMA,
    Blueprint,
    BlueprintInputs,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import trigger
from homeassistant.helpers.script import Script
from homeassistant.util.yaml import load_yaml

from custom_components.android_device_control import services
from custom_components.android_device_control.const import (
    DOMAIN,
    EVENT_NOTIFICATION_ACKNOWLEDGED,
    EVENT_NOTIFICATION_EXPIRED,
)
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
        if name == "notification_ended":
            options["reason"] = "replaced"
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


async def test_escalation_blueprint_targets_backup_person_on_matching_expiry(
    automation,
):
    hass = automation
    blueprint = Blueprint(
        load_yaml("blueprints/automation/escalate_android_alert.yaml"),
        expected_domain="automation",
        schema=BLUEPRINT_SCHEMA,
    )
    inputs = BlueprintInputs(
        blueprint,
        {
            "use_blueprint": {
                "input": {
                    "primary_device": "original",
                    "alert_tag": "fridge",
                    "backup_person": "person.alex",
                    "message": "Check the fridge",
                }
            }
        },
    )
    inputs.validate()
    config = inputs.async_substitute()
    triggers = await trigger.async_validate_trigger_config(
        hass, cv.TRIGGER_SCHEMA(config["triggers"])
    )
    actions = Script(hass, cv.SCRIPT_SCHEMA(config["actions"]), "Escalation", DOMAIN)
    calls = []

    async def record(call):
        calls.append(call.data)

    services.async_register_services(hass)
    schema = hass.services.async_services()[DOMAIN]["notify_urgent"].schema
    hass.services.async_register(DOMAIN, "notify_urgent", record, schema=schema)

    async def run(variables, context):
        await actions.async_run(variables, context)

    remove = await trigger.async_initialize_triggers(
        hass, triggers, run, DOMAIN, "Backup", logging.getLogger(__name__).log
    )
    assert remove
    try:
        event = {
            "device_id": "original",
            "tag": "fridge",
            "reason": "attempts_exhausted",
        }
        hass.bus.async_fire(EVENT_NOTIFICATION_ACKNOWLEDGED, event)
        hass.bus.async_fire(
            EVENT_NOTIFICATION_EXPIRED, {**event, "device_id": "unrelated"}
        )
        hass.bus.async_fire(EVENT_NOTIFICATION_EXPIRED, {**event, "tag": "door"})
        hass.bus.async_fire(EVENT_NOTIFICATION_EXPIRED, event)
        await hass.async_block_till_done()
        (call,) = calls
        assert call["person_entity_id"] == ["person.alex"]
        assert call["message"] == "Check the fridge"
        assert call["channel"] == "Urgent"
    finally:
        remove()
        await services.async_unregister_services(hass)
