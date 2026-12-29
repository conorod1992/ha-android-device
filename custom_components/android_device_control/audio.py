"""Read the Companion audio sensors without guessing device-specific ranges."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .device import MOBILE_APP_DOMAIN, AndroidTarget


def audio_entity_id(
    hass: HomeAssistant, target: AndroidTarget, sensor: str
) -> str | None:
    """Resolve the current entity ID, including sensors renamed by the user."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "sensor", MOBILE_APP_DOMAIN, f"{target.webhook_id}_{sensor}"
    )
    if not entity_id or not (entry := registry.async_get(entity_id)):
        return None
    if entry.device_id != target.device_id or entry.disabled:
        return None
    return entity_id


def active_media_package(hass: HomeAssistant, target: AndroidTarget) -> str | None:
    """Identify a single playing app, or a single paused app when none is playing."""
    entity_id = audio_entity_id(hass, target, "media_session")
    state = hass.states.get(entity_id) if entity_id else None
    if state is None or state.state.casefold() in {"unknown", "unavailable"}:
        return None
    # Companion keys these attributes by package, not by an entity name.
    sessions = {
        key.removeprefix("playback_state_"): value.casefold()
        for key, value in state.attributes.items()
        if key.startswith("playback_state_") and isinstance(value, str)
    }
    for status in ("playing", "paused"):
        matches = [package for package, value in sessions.items() if value == status]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


@dataclass(frozen=True, slots=True)
class Volume:
    """One volume reading and the stream's inclusive range."""

    level: int
    minimum: int
    maximum: int

    def level_at(self, percentage: int) -> int:
        """Map 0 to the minimum and 100 to the maximum, rounding halves up."""
        return self.minimum + ((self.maximum - self.minimum) * percentage + 50) // 100

    @property
    def percentage(self) -> int:
        """Report the actual level as a percentage of the settable range."""
        width = self.maximum - self.minimum
        return ((self.level - self.minimum) * 100 + width // 2) // width


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise TypeError
    parsed = float(value)
    if not parsed.is_integer():
        raise ValueError
    return int(parsed)


def read_volume(state: State | None) -> Volume | None:
    """Require a current reading and both bounds from the same sensor."""
    if state is None:
        return None
    try:
        reading = Volume(
            _integer(state.state),
            _integer(state.attributes.get("min")),
            _integer(state.attributes.get("max")),
        )
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        not 0 <= reading.minimum <= reading.level <= reading.maximum
        or reading.maximum == reading.minimum
    ):
        return None
    return reading


def volume_level(
    hass: HomeAssistant, target: AndroidTarget, stream: str, percentage: int
) -> int:
    """Convert separately for each phone, failing closed when metadata is missing."""
    sensor = "volume_music" if stream == "media" else f"volume_{stream}"
    entity_id = audio_entity_id(hass, target, sensor)
    reading = read_volume(hass.states.get(entity_id)) if entity_id else None
    if reading is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="volume_sensor_unavailable",
            translation_placeholders={
                "device_name": target.device_name,
                "stream": stream,
            },
        )
    return reading.level_at(percentage)
