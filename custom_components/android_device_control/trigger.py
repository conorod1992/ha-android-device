"""Automation editor triggers for Android Device Control events."""

from __future__ import annotations

from typing import ClassVar

import voluptuous as vol
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.trigger import (
    Trigger,
    TriggerActionRunner,
    TriggerConfig,
    TriggerNotTriggeredReporter,
)
from homeassistant.helpers.typing import ConfigType

from .const import (
    EVENT_NOTIFICATION_ACKNOWLEDGED,
    EVENT_NOTIFICATION_ACTION,
    EVENT_NOTIFICATION_ENDED,
    EVENT_NOTIFICATION_EXPIRED,
    EVENT_NOTIFICATION_RECEIVED,
    EVENT_NOTIFICATION_SNOOZED,
)
from .notification_payloads import ACTION_ID_PATTERN

_COMMON_FILTERS = {
    vol.Optional("device_id"): vol.All(str, vol.Length(min=1)),
    vol.Optional("tag"): vol.All(str, vol.Length(min=1)),
}
_EVENT_FIELDS = frozenset(
    {
        "device_id",
        "session_id",
        "group_id",
        "tag",
        "action_id",
        "response_text",
        "attempts",
        "snoozed_until",
        "reason",
        "reconciled_after_restart",
    }
)


class NotificationTrigger(Trigger):
    """Match optional filters before running an automation in the event context."""

    event_type: ClassVar[str]
    description: ClassVar[str]
    filters: ClassVar[dict] = _COMMON_FILTERS

    @classmethod
    async def async_validate_config(
        cls, _hass: HomeAssistant, config: ConfigType
    ) -> ConfigType:
        """Validate only the options exposed for this event."""
        return vol.Schema({vol.Optional("options", default=dict): cls.filters})(config)

    def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
        """Keep only the options validated for this trigger."""
        super().__init__(hass, config)
        self._options = config.options or {}

    async def async_attach_runner(
        self,
        run_action: TriggerActionRunner,
        did_not_trigger: TriggerNotTriggeredReporter | None = None,  # noqa: ARG002 - HA interface
    ) -> CALLBACK_TYPE:
        """Listen until this automation is disabled or reloaded."""

        @callback
        def receive(event: Event) -> None:
            if any(
                event.data.get(key) != value for key, value in self._options.items()
            ):
                return
            fields = {k: v for k, v in event.data.items() if k in _EVENT_FIELDS}
            run_action(fields, self.description, event.context)

        return self._hass.bus.async_listen(self.event_type, receive)


class AnsweredTrigger(NotificationTrigger):
    """A button was pressed or a text response was submitted."""

    event_type = EVENT_NOTIFICATION_ACTION
    description = "Android notification answered"
    filters = _COMMON_FILTERS | {
        vol.Optional("action_id"): vol.All(str, vol.Match(ACTION_ID_PATTERN)),
    }


class ReceivedTrigger(NotificationTrigger):
    """Companion returned a requested receipt."""

    event_type = EVENT_NOTIFICATION_RECEIVED
    description = "Android notification received"


class AcknowledgedTrigger(NotificationTrigger):
    """A managed alert was acknowledged."""

    event_type = EVENT_NOTIFICATION_ACKNOWLEDGED
    description = "Android alert acknowledged"


class SnoozedTrigger(NotificationTrigger):
    """The next attempt was deferred on a phone."""

    event_type = EVENT_NOTIFICATION_SNOOZED
    description = "Android alert snoozed"


class EndedTrigger(NotificationTrigger):
    """A managed alert was deliberately stopped or replaced."""

    event_type = EVENT_NOTIFICATION_ENDED
    description = "Android alert stopped or replaced"
    filters = _COMMON_FILTERS | {
        vol.Optional("reason"): vol.In({"stopped", "replaced"})
    }


class ExpiredTrigger(NotificationTrigger):
    """A managed alert stopped repeating without an acknowledgement."""

    event_type = EVENT_NOTIFICATION_EXPIRED
    description = "Android alert expired"
    filters = _COMMON_FILTERS | {
        vol.Optional("reason"): vol.In(
            {"attempts_exhausted", "deadline_reached", "restart"}
        ),
    }


async def async_get_triggers(_hass: HomeAssistant) -> dict[str, type[Trigger]]:
    """Offer the same events to the editor and YAML automations."""
    return {
        "notification_action": AnsweredTrigger,
        "notification_received": ReceivedTrigger,
        "notification_acknowledged": AcknowledgedTrigger,
        "notification_snoozed": SnoozedTrigger,
        "notification_ended": EndedTrigger,
        "notification_expired": ExpiredTrigger,
    }
