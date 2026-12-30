"""Expand notification recipients from current Home Assistant registry data."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Any

import voluptuous as vol
from homeassistant.const import STATE_HOME
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .device import MOBILE_APP_DOMAIN, android_registrations


def _android_devices(hass: HomeAssistant) -> dict[str, tuple[str | None, str | None]]:
    """Index enabled Android registrations by HA device, area and owner."""
    registry = dr.async_get(hass)
    result = {}
    for device_id, data in android_registrations(hass):
        if not (device := registry.async_get(device_id)) or device.disabled:
            continue
        result[device.id] = (device.area_id, data.get("user_id"))
    return result


def _trackers(hass: HomeAssistant, person: State) -> set[str]:
    """Prefer explicit Companion trackers over a shared account login."""
    registry = er.async_get(hass)
    return {
        tracker.device_id
        for entity_id in person.attributes.get("device_trackers", ())
        if (tracker := registry.async_get(entity_id))
        and tracker.platform == MOBILE_APP_DOMAIN
        and tracker.device_id
    }


def _people(
    hass: HomeAssistant, devices: dict[str, tuple[str | None, str | None]]
) -> dict[str, set[str]]:
    """Never infer ownership from a display name or a non-Companion tracker."""
    people = hass.states.async_all("person")
    assignments = {person.entity_id: _trackers(hass, person) for person in people}
    assigned = set().union(*assignments.values())
    unassigned: dict[str, set[str]] = defaultdict(set)
    for device_id, (_, user_id) in devices.items():
        if user_id and device_id not in assigned:
            unassigned[user_id].add(device_id)
    for person in people:
        if not assignments[person.entity_id] and (
            owner := person.attributes.get("user_id")
        ):
            assignments[person.entity_id] = unassigned[owner]
    return assignments


def recipient_key(data: dict[str, Any]) -> str:
    """Match the original selection without persisting person or area names."""
    selection = [
        sorted(set(data.get(field, ())))
        for field in ("device_id", "person_entity_id", "area_id")
    ]
    signature = json.dumps([*selection, data.get("home_only", False)])
    return hashlib.sha256(signature.encode()).hexdigest()


def notification_recipients(hass: HomeAssistant, data: dict[str, Any]) -> list[str]:
    """Snapshot the union, with an optional presence filter on all recipients."""
    explicit = data.pop("device_id", [])
    people = data.pop("person_entity_id", [])
    areas = data.pop("area_id", [])
    home_only = data.pop("home_only", False)
    if not (people or areas or home_only):
        if not explicit:
            raise vol.Invalid("Choose a device, person, area or everyone at home")
        return explicit

    devices = _android_devices(hass)
    selected = set(explicit)
    selected.update(key for key, (area, _) in devices.items() if area in areas)
    if people or home_only:
        assignments = _people(hass, devices)
        for person in people:
            selected.update(assignments.get(person, set()).intersection(devices))
        if home_only:
            if (explicit or people or areas) and not selected.intersection(devices):
                raise vol.Invalid("No Android devices match these recipients")
            candidates = selected if explicit or people or areas else set(devices)
            if not any(
                ids & candidates & devices.keys() for ids in assignments.values()
            ):
                raise vol.Invalid("No selected Android phone is linked to a person")
            home = {
                device_id
                for person, ids in assignments.items()
                if hass.states.is_state(person, STATE_HOME)
                for device_id in ids
                if device_id in devices
            }
            selected = selected & home if (explicit or people or areas) else home
    if not selected and not home_only:
        raise vol.Invalid("No Android devices match these recipients")
    return list(
        dict.fromkeys([key for key in explicit if key in selected] + sorted(selected))
    )
