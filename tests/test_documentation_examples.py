"""Keep complete user recipes valid for Home Assistant's script parser."""

import asyncio
import re
from pathlib import Path

import pytest
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import trigger
from homeassistant.util.yaml import parse_yaml

from custom_components.android_device_control import services
from custom_components.android_device_control.const import DOMAIN


@pytest.mark.parametrize(
    ("filename", "at_least"), [("README.md", 33), ("docs/NOTIFICATION_EXAMPLES.md", 8)]
)
async def test_recipes_parse_as_home_assistant_actions(tmp_path, filename, at_least):
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    dr.async_setup(hass)
    async with asyncio.timeout(10):
        await asyncio.gather(
            hass.config_entries.async_initialize(), dr.async_load(hass, load_empty=True)
        )
    await trigger.async_setup(hass)
    services.async_register_services(hass)
    actions = hass.services.async_services()[DOMAIN]
    source = Path(filename).read_text(encoding="utf-8")
    fence = chr(96) * 3
    examples = re.findall(fence + r"yaml\n(.*?)" + fence, source, re.DOTALL)
    try:
        assert len(examples) >= at_least
        for example in examples:
            data = parse_yaml(example)
            sequence = data.get("sequence", data.get("actions", [data]))
            if "triggers" in data:
                await trigger.async_validate_trigger_config(
                    hass, cv.TRIGGER_SCHEMA(data["triggers"])
                )
            for step in sequence:
                if (action := step.get("action", "")).startswith(DOMAIN + "."):
                    name = action.split(".")[1]
                    actions[name].schema(step["data"])
            cv.SCRIPT_SCHEMA(sequence)
    finally:
        await services.async_unregister_services(hass)
        await hass.async_block_till_done()
        hass.import_executor.shutdown(wait=False)
