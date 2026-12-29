"""Install the Mobile App runtime indexes used by simulated notify transports."""

from types import SimpleNamespace


def register_routes(hass, *targets):
    mobile = hass.data.setdefault("mobile_app", {})
    devices = mobile.setdefault("devices", {})
    notify = mobile.setdefault("notify", SimpleNamespace(registered_targets={}))
    for target in targets:
        devices.setdefault(target.webhook_id, SimpleNamespace(id=target.device_id))
        notify.registered_targets[target.notify_service] = target.webhook_id
