# Companion command compatibility matrix

The original command inventory was reviewed on 2026-10-31. The v3 changes also account for [Companion 2026.10.1](https://github.com/home-assistant/android/tree/2026.10.1), [Companion 2026.12.3](https://github.com/home-assistant/android/tree/2026.12.3) and the [pinned Android cloud relay](https://github.com/home-assistant/mobile-apps-fcm-push/blob/9909bdf4a1b98cc2eee774582e7c498c63f4b713/functions/android.js). Dispatch, receipt, display and acknowledgement have separate meanings.

## Companion notification-command wrappers

| Documented Android command | Status | Friendly action / reason |
| --- | --- | --- |
| `clear_notification` | Implemented | `clear_notification` |
| `command_activity` | Implemented | `launch_activity`; standard AlarmClock actions `set_alarm`, `dismiss_alarm`, `snooze_alarm`, `show_alarms`, `set_timer`, `dismiss_expired_timers`, and `show_timers` |
| `command_app_lock` | Implemented | `set_app_lock` |
| `command_auto_screen_brightness` | Implemented | `set_auto_brightness` |
| `command_bluetooth` | Implemented | `set_bluetooth`; Android 12 or older only |
| `command_ble_transmitter` | Implemented | `set_ble_transmitter`, `configure_ble_transmitter`; includes every documented setting |
| `command_beacon_monitor` | Implemented | `set_beacon_monitor` |
| `command_broadcast_intent` | Implemented | `send_broadcast_intent` requires a package. URI and MIME type are for activities only. |
| `command_dnd` | Implemented | `set_do_not_disturb` |
| `command_flashlight` | Implemented | `set_flashlight` |
| `command_high_accuracy_mode` | Implemented | `set_high_accuracy_mode`, `set_high_accuracy_interval` |
| `command_launch_app` | Implemented | `launch_app` |
| `command_media` | Implemented | `media_control` sends the required package explicitly or resolves a unique playing or paused app from the Companion Media session sensor |
| `command_ringer_mode` | Implemented | `set_ringer_mode` |
| `command_screen_brightness_level` | Implemented | `set_screen_brightness`; friendly 0–100% converted to raw 0–255, with legacy raw YAML retained |
| `command_screen_off_timeout` | Implemented | `set_screen_timeout` |
| `command_screen_on` | Implemented | `turn_screen_on` sends no preference change unless `keep_screen_on` is set. |
| `command_stop_tts` | Implemented | `stop_tts` |
| `command_persistent_connection` | Implemented | `set_persistent_connection`; all four modes |
| `command_update_sensors` | Implemented | `update_sensors` |
| `command_volume_level` | Implemented | `set_volume` accepts raw levels and sensor-based percentages, including the Android 17+ assistant stream |
| `command_wake_word_detection` | Implemented | `set_wake_word_detection` |
| `command_webview` | Implemented | `open_webview`; paths and `entityId:` forms |
| `remove_channel` | Implemented | `remove_notification_channel` |
| `request_location_update` | Implemented | `request_location_update` |
| `kiosk_*` | Not applicable | iOS-only. The deprecated wrappers were removed. Raw commands still reject these messages. |
| `clear_badge` | Not applicable | Documented for Apple platforms, not Android |
| `update_complications` | Not applicable | Apple Watch only |
| `update_widgets` | Not applicable | Listed in the cross-platform table but not the Android command table |

No currently documented Android command is deliberately deferred. `send_command` provides a guarded path for future `command_*` messages until a typed action is released.

## Friendly standard Android intents

These actions use `command_activity` as transport but expose public Android or provider
contracts instead of raw fields.

| Friendly action | Contract | Compatibility notes |
| --- | --- | --- |
| `open_url` | `ACTION_VIEW` | Any absolute URI Android can resolve |
| `share_text` | `ACTION_SEND` + `text/plain` | Uses encoded `EXTRA_TEXT` and optional `EXTRA_SUBJECT`; opens a handler only |
| `share_url` | `ACTION_SEND` + `text/plain` | Validated HTTP(S) URL with optional accompanying text and subject |
| `show_map` | `geo:` / Waze URL | Generic Android, optional Google Maps targeting, Waze web fallback |
| `navigate_to` | `geo:` / Google Maps URLs / Waze Deep Links | Generic handling cannot guarantee turn-by-turn; provider modes are validated |
| `dial_number` | `ACTION_DIAL` | UI only. Dial codes can contain `*` and `#`. The latter is escaped as `%23`. |
| `compose_sms` | `ACTION_SENDTO` + `smsto:` | Composition UI only |
| `compose_email` | `ACTION_SENDTO` + `mailto:` | Email-capable handlers; composition UI only |
| `create_calendar_event` | `ACTION_INSERT` + Calendar URI/extras | Opens editor; naive datetimes use Home Assistant's timezone |
| `web_search` | `ACTION_WEB_SEARCH` | Generic Android handler; no Google hardcoding |
| `open_settings` | curated `Settings` constants | API levels are recorded in code; OEM resolution can differ |
| `open_app_settings` | details, notifications, overlay, write settings | Permissions are reached through Application details |
| `open_camera` / `open_video_camera` | standard media capture actions | No activity result, remote capture, or retrieval |
| `open_entity` | Companion `entityId:` webview | Reuses `command_webview` |
| `find_phone` / `stop_find_phone` | bounded alarm-channel notification or TTS session | Immediate first attempt, configurable interval and maximum, per-device restart semantics, actionable Stop button |

The settings list deliberately omits candidates without a stable public contract,
including a package-scoped permissions deep link and Android Auto. App-specific battery
optimisation exemption requests are also omitted because they carry policy and
permission requirements inappropriate for a generic remote action.

## Structured intent extras

`launch_activity` and `send_broadcast_intent` accept either the legacy raw string or a
typed `structured_extras` list. The exposed, safely coercible subset of the Companion
parser is: strings, booleans, integers, longs, floats, doubles, and integer lists.
Strings use `String.urlencoded`; integer lists use Companion's semicolon format.
Raw input remains untouched for backwards compatibility.

Structured integers and list entries must fit Android's signed 32-bit integer range;
longs must fit the signed 64-bit range. Fractional, boolean, and nonfinite integer
values are rejected rather than truncated. Timed calendar inputs are normalized to
UTC for ordering, with naive values interpreted in Home Assistant's timezone.

The current Companion source has a defect in its URL-decoded string-array branches:
each element decodes the full joined value. Structured string arrays are deliberately
omitted rather than serialized unreliably. Advanced users can retain raw extras for
receiver-specific cases.

Android's arbitrary running-timer dismissal is deliberately not wrapped. The standard
`ACTION_DISMISS_TIMER` contract requires a timer-specific data URI, and neither the
Mobile App registration nor a documented Companion sensor exposes those URIs. The
implemented `dismiss_expired_timers` action uses the standard no-URI behavior instead.

## Device selection and delivery

The integration verifies the current Mobile App device and webhook before sending. If a duplicate registration name displaces a named notify service, the Mobile App sender can address the webhook directly. Unverified routes fail closed. Person and area expansion uses current HA person states and registry links. See [recipient rules](../README.md#choose-recipients).

Identifiable Wear OS devices can receive simple notifications, clear tags, speak or stop speech, request sensor updates and use supported BLE commands. The [watch handler](https://github.com/home-assistant/android/blob/2026.10.1/wear/src/main/kotlin/io/homeassistant/companion/android/notifications/MessagingManager.kt) handles fewer fields than the phone app. There is no universal device capability flag. The integration uses model and build metadata to reject unsupported command and question paths when it recognizes a watch.

Interactive commands request high priority. Background sensor, BLE and connection commands keep normal delivery unless explicitly configured.

| Operation | Requested cloud retention while offline |
| --- | --- |
| Ordinary notification | Provider default unless you set `expires_after` or `data.ttl` |
| Urgent notification, including the backup blueprint | One hour by default. Override with `expires_after` or `data.ttl` |
| Managed alert | Until the next attempt or scheduled clear. A retained final push defaults to an hour. Use `expires_after` to limit each push or extend the retained last push up to the button lifetime |
| Notification and question clears | Up to 24 hours |
| `ask_and_wait` | Remaining wait at dispatch, up to one hour |
| Find Phone and its cleanup, speech and phone tests | Immediate only |

`expires_after` takes a Home Assistant duration in seconds, clock format or a duration mapping. On `notify` and `notify_urgent`, use **one** of this option and raw `data.ttl` (integer milliseconds, 0 to 2419200000). Offline delivery depends on the push provider. Local push does not provide an offline queue. [FCM does not guarantee delivery order](https://firebase.google.com/docs/cloud-messaging/customize-messages/collapsible-message-types). A clear or earlier send can arrive after a later push. Prefer distinct tags for unrelated messages and avoid rapid reuse of a cleared tag.

If Home Assistant cannot read the session store, a one-off urgent notification still goes out. Its response reports `session_tracking: false` and the actual tag. It uses a separate tag to protect existing sessions and skips receipt tracking. The integration retries reading the original file and leaves it untouched until it can be read.

While the relay drops numeric `ttl: 0`, the integration uses `ttl: 1`. [Firebase Admin uses milliseconds](https://firebase.google.com/docs/reference/admin/node/firebase-admin.messaging.androidconfig#androidconfigttl) and [FCM rounds down to seconds](https://firebase.google.com/docs/reference/fcm/rest/v1/projects.messages#AndroidConfig). This is a relay workaround. It requests delivery without offline queuing. Android, connectivity and server policy can still delay or discard a request.

## Friendly notifications

- `notify` supports presentation, click action, grouping, countdown and JSON-compatible extra fields. Typed options win. Managed keys cannot be supplied in `data`. Cloud delivery has a fixed allowlist. The low and minimum importance options require a separate channel because Android may retain changes to General. Existing channel settings, Do Not Disturb and user preferences still apply.
- `notify_urgent` defaults to the Urgent channel. Repeated alerts deliberately omit `alert_once`. `notify_progress` and `notify_live_update` default it to true, so Companion requests a single audible alert on same-tag updates. Android decides the actual sound. `notify_live_update` needs a title, an Android 16+ phone and a stable 1–64 character `[A-Za-z0-9_-]` tag. Promotion is a system decision.
- `notify_image` sends the attachment reference. Home Assistant does not fetch it. `show_in_android_auto` maps to `car_ui`. `require_unlock` maps to `authenticationRequired` for supported action buttons on Android 12+.
- `confirm_delivery` uses a unique per-send, per-device correlation ID. The [Companion receipt handler](https://github.com/home-assistant/android/blob/2026.10.1/app/src/main/kotlin/io/homeassistant/companion/android/notifications/MessagingManager.kt#L332-L339) echoes notification data. The relay strips arbitrary keys, so a namespaced `titleLocKey` carries the ID alongside the original local field. This compatibility workaround relies on a currently unused localization key. Conflicting IDs, wrong webhook IDs, duplicate receipts and tag-only receipts are ignored.
- `test_phone` measures the round trip from HA dispatch to a matching Companion event. A timeout can also mean the receipt path failed. Mobile App sometimes logs transport failures without raising an exception.

## Questions and managed alerts

Button tokens map a logical ID to a specific session and device. HA retains up to 100 ordinary prompt mappings and 100 outstanding receipt mappings for up to 24 hours. Every sent question has its own token. An explicit tag controls replacement. A text question without a tag gets a private tag for closing the reply. The integration delays the clear briefly to allow [Companion’s inline reply history](https://github.com/home-assistant/android/blob/2026.10.1/app/src/main/kotlin/io/homeassistant/companion/android/notifications/NotificationActionReceiver.kt#L60-L90) to be posted. `allow_multiple_replies` accepts repeated submissions, including duplicate text.

`first_response_wins` assigns a shared group ID. The first valid response claims the group before any network cleanup begins. Later replies cannot win the same group. `ask_and_wait` always uses this policy, registers the waiter before sending and limits the wait to one hour. The script can return while slower sends and best-effort cleanup finish. The pending script is transient.

`notify_until_acknowledged` uses an independent lock per device and tag. A new send must succeed before retiring the prior owner. Each session has a finite schedule. On expiry the final alert remains visible by default. An acknowledgement, an explicit stop or a new message with the same tag retires the previous button. Up to 100 active and late-action records are persisted, with active sessions taking priority. The action token lifetime is 24 hours from the initial send.

Config-entry reloads preserve repeats in memory. Restoring message content after a full restart is opt-in. Pending snoozes otherwise use generic text. The [migration guide](UPGRADING.md) explains storage and expiry. Resumption keeps the original deadline, skips missed slots and never replays a backlog. Backups join the remaining slots on that same schedule. HA can escalate using built-in backup recipients, a final channel change, speech or the [backup person blueprint](../blueprints/automation/escalate_android_alert.yaml). The alert expiry event includes identifiers, reason and attempt count without the original message.

## Find Phone notification behavior

Each ringtone attempt sends a notification with `ttl: 1`, `priority: high`,
`channel: alarm_stream`, and the namespaced integration tag. Companion categorises it as an alarm and
uses the configured alarm-channel sound on the alarm audio stream at its current volume.
It does not force maximum volume. TTS mode uses `alarm_stream_max`; Companion saves the
current alarm-stream volume, maximises it for playback, then restores the saved value.
When requested, TTS mode also posts a low-importance control notification so the same
actionable Stop button is available without adding a second audible alert.

Sessions repeat by default, are bounded to 10 attempts at 15-second intervals, and are
keyed by Home Assistant device ID. Screen wake and flashlight-on are first-attempt-only.
Later attempts send only ringtone or TTS. A new session replaces the old session for the
same device; other devices are independent. Users should choose an interval appropriate
to their configured alarm-channel sound, which can be long or ramp gradually.

Stop sends `command_stop_tts` only for a known TTS-mode session and always clears the
integration notification. A ringtone session therefore cannot interrupt unrelated TTS.
Clearing a notification cannot guarantee Android immediately terminates channel audio
already playing. The `turn_off_flashlight` start option applies on normal session cleanup only if the integration dispatched the on command. It cannot infer prior torch state. The explicit stop action can request off even without an active session.

An active session is identified by its Stop token. For post-restart cleanup the integration validates the expected tag and returned routing metadata. Cloud push drops the custom keys, so the server webhook can identify the phone. A newer active session blocks stale cleanup. Restart cleanup never guesses which speech or flashlight state belongs to a previous session.

Start, stop, replacement, and repeat dispatch are serialized per device. Stop waits
for an in-flight initial or repeat dispatch before clearing. Repeating tasks use the
config entry's background-task lifecycle and do not hold up Home Assistant idle waits.

Session state is deliberately ephemeral: it is neither stored nor restored, and no
attempts resume after restart. Unload and Home Assistant shutdown cancel tasks and
remove listeners without broadcasting cleanup to every device. Companion sensors are
not required; interactive state is not treated as a stop signal because waking the
screen would make it true.

`speak` uses Companion's documented `message: TTS` contract and exposes only default music
playback, `alarm_stream`, and `alarm_stream_max`. Dispatch cannot prove playback; the
device TTS engine, locale, audio state, Android restrictions, and Companion settings
remain authoritative. `find_phone` reuses the same TTS payload builder without changing
its behavior.

`check_device` sends no command. Its action response reports facts available from Home
Assistant's device registry and current Mobile App registration: registration presence,
reported OS/app metadata, push support, and exact notify-target resolution. Compatibility
observations are metadata-based, while Android permissions and actual command execution
are explicitly left unknown.
