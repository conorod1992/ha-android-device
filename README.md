# Android Device Control for Home Assistant

Control your Android phone or tablet from Home Assistant using simple, selectable actions.

**Android Device Control** is a custom Home Assistant integration that makes the official Android commands built into the Home Assistant Companion App easier to use in automations and scripts.

With Android Device Control you can

- change ringer mode, volume, brightness and screen timeout
- control the flashlight and request sensor or location updates
- set alarms and timers, open maps and launch apps
- send a question to everyone home and use the first reply in the same script
- repeat a notification until acknowledged and escalate an unanswered alert
- ring a phone from a shared [Find phone card](#find-phone-card), speak a message or send an advanced intent.

You normally **do not need to know your `notify.mobile_app_*` action name, Android intent syntax, webhook ID, or device ID**. Select your Android device in the Home Assistant action editor and the integration handles the mapping for you.

> [!NOTE]
> This integration does not install anything extra on your Android device. It uses the official Home Assistant Companion App and its existing notification-command support.

[Installation options](#installation) · [Open in standalone HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=conorod1992&repository=ha-android-device&category=integration) · [Add integration after installation](https://my.home-assistant.io/redirect/config_flow_start/?domain=android_device_control)

## Contents

- [Upgrading from v2](#upgrading-from-v2)
- [Requirements](#requirements)
- [Installation](#installation)
- [Getting started](#getting-started)
- [Find phone card](#find-phone-card)
- [Available actions](#available-actions)
- [Permissions and Android limitations](#permissions-and-android-limitations)
- [Notifications](#notifications)
- [Find phone](#find-phone)
- [Open, share and send things to your phone](#open-share-and-send-things-to-your-phone)
- [Alarms and timers](#alarms-and-timers)
- [Speaking on a device](#speaking-on-a-device)
- [Checking device compatibility](#checking-device-compatibility)
- [Advanced Android actions](#advanced-android-actions)
- [Troubleshooting](#troubleshooting)
- [Technical details](#technical-details)
- [Development](#development)

## Upgrading from v2

Before upgrading, check any automations that send repeating alerts, use low-importance channels or call the old kiosk actions. See the [v3 migration checklist](docs/UPGRADING.md) for all changes and examples.

- **Repeating alerts stay visible** after the last interval unless you set `clear_on_expiry: true`. Repeating after a restart is opt-in because it requires saving the notification content.
- **Progress and Live Updates** request sound and vibration only on the first update. Use `alert_once: false` to request an alert on every update.
- **Wake screen** leaves Companion’s Keep screen on preference alone unless you explicitly change it.
- **The eight deprecated iOS kiosk actions have been removed.** Broadcast intents require a package and reject URI and MIME fields.

## Requirements

You need:

- **Home Assistant 2026.7.2 or newer**
- the official **Home Assistant Companion App for Android**
- the Android device registered with the same Home Assistant server
- push notifications enabled for that device

Most device-control commands must also be enabled in the Companion App:

1. Open the **Home Assistant Companion App** on the Android device.
2. Open **Settings → Companion app**.
3. Find **Notification commands** and make sure the commands you want to use are enabled.

Some actions require extra Android permissions. For example, changing brightness requires permission to modify system settings. See [Permissions and Android limitations](#permissions-and-android-limitations).

> [!IMPORTANT]
> Home Assistant can confirm that it sent a request to the Companion App, but it cannot guarantee that Android carried it out. Android permissions, battery restrictions, device-manufacturer changes, or the receiving app can still prevent or alter the result.

## Installation

### Marketplace (Home Assistant 2026.11 and newer)

1. Open **Settings → Marketplace** and search for **Android Device Control**.
2. If it is missing, choose **Add from link**, connect GitHub if prompted and enter `https://github.com/conorod1992/ha-android-device`. Select **Add**. Choose **Integration** if asked for the type.
3. Open **Android Device Control** and install it. Adding the link alone only lists the repository.
4. Restart Home Assistant. For a first installation, go to **Settings → Devices & services → Add integration** and select **Android Device Control**. Keep your existing entry when updating.

Home Assistant includes [Marketplace](https://www.home-assistant.io/integrations/marketplace/) on these versions. Skip the standalone HACS installation.

### Standalone HACS (Home Assistant 2026.7.2 through 2026.10)

1. Open **HACS** and add `https://github.com/conorod1992/ha-android-device` under **Custom repositories** as an **Integration**.
2. Find **Android Device Control** in HACS and download it.
3. Restart Home Assistant. For a first installation, go to **Settings → Devices & services → Add integration** and select **Android Device Control**. Keep your existing entry when updating.

### Manual installation

1. Download or clone this repository.
2. Copy the folder:

   ```text
   custom_components/android_device_control
   ```

   into the `custom_components` folder inside your Home Assistant configuration directory.

3. Restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration**.
5. Search for **Android Device Control** and complete setup.

After setup, the integration checks the Android Companion App devices already registered with Home Assistant.

No manual pairing or `notify.mobile_app_*` mapping is required.

If setup names devices that need attention, you can finish setup and then open
**Developer tools → Actions → Android Device Control: Check device compatibility**.
Inspect each named device for its registration, push support, and notify-target status.

## Getting started

Start with the actions in an **automation** or **script**. Home Assistant’s trigger picker also includes Android Device Control events. Dashboard controls are optional and off by default.

### Example using the Home Assistant UI

To make a phone vibrate:

1. Open an automation or script.
2. Add an **action**.
3. Search for **Android Device Control**.
4. Choose **Set ringer mode**.
5. Select the Android device.
6. Choose **Vibrate**.
7. Save and run the automation or script.

That is all that is required for normal use.

![Set ringer mode with a selected demo Pixel 9 and Vibrate mode](docs/images/action-editor.jpg)

Example from Home Assistant's action editor using a demo device.

The YAML equivalent is:

```yaml
action: android_device_control.set_ringer_mode
data:
  device_id: YOUR_DEVICE_ID
  mode: vibrate
```

The examples below use YAML because it is compact and easy to copy, but the normal actions also provide Home Assistant UI fields and selectors.

Advanced choices, notification delivery settings, intent extras, and Find Phone repeat
tuning are grouped in collapsed sections. Expand them when needed. YAML field names remain flat.

### Find phone card

After installing or updating Android Device Control, restart Home Assistant and complete setup if needed. Refresh your browser or reopen Companion. The integration registers the card automatically. You do not need a separate frontend download, dashboard resource or dashboard entities.

1. Edit a dashboard and select **Add card → By card**. Search for **Find phone**.
2. Select the Android phones or tablets to include. Add an optional card title and nicknames, then choose ringing or speech and whether to use the flashlight.
3. Save the card. Select a phone and tap **Ring** or **Speak**. Select the same phone to **Stop** it.

<img src="docs/images/find-phone.png" alt="Find phone card with two phones, battery levels and an active search" width="360">

The card follows Home Assistant’s light or dark theme. The indicator tracks the integration’s Find Phone session, including searches started by automations. [See the setup guide](docs/FIND_PHONE_CARD.md) for the visual editor, optional phone details, YAML and troubleshooting.

### Optional dashboard controls

In **Settings → Devices & services → Android Device Control**, open **Configure** and select the Android phones or tablets you want to control. Each selection adds a Find Phone button, a ringer mode selector and a media volume slider. They appear on the existing Mobile App device page, follow its area and can be added to any dashboard. If a device is re-enabled or receives a push registration later, the controls recheck availability automatically. A local retry runs once a minute for missing routes and sends nothing to the phone.

Enable the **Ringer mode** and **Volume level (music)** sensors in Companion to use the audio controls. Controls show the phone’s reported state and are unavailable without a valid sensor reading. Changing the selection updates only the controls. Removing a selection leaves the original Mobile App device and sensors in place.

For a dashboard count, turn on **Show a count of unacknowledged alerts across all phones** in the same options. The **Unacknowledged Android alerts** sensor works even if no devices are selected for controls. It counts phone notifications with usable acknowledgement buttons, including retained alerts, and snoozed reminders. One alert sent to two phones counts as two. The sensor stores no message, device, tag or session details. Use `list_active_alerts` for the details in a script.

You can separately enable **Add a Stop all alerts button for all phones**. Pressing it requests an immediate stop and clear for every managed alert, including backups and retained notifications. Keep this global button on a trusted dashboard. It works without selecting any individual phone controls.

## Available actions

The integration includes friendly actions for most supported tasks.

### Sound and media

| Action | What it does |
| --- | --- |
| `set_ringer_mode` | Set normal, vibrate, or silent mode |
| `set_volume` | Set a stream level or a percentage of the phone’s reported range |
| `set_do_not_disturb` | Change Do Not Disturb mode |
| `media_control` | Play, pause, skip, rewind, and more |
| `speak` | Speak text using Companion App TTS |
| `stop_tts` | Stop current Companion App TTS |
| `find_phone` | Repeatedly sound a phone until stopped |
| `stop_find_phone` | Stop an active Find Phone session |

### Screen and device controls

| Action | What it does |
| --- | --- |
| `turn_screen_on` | Wake the screen |
| `set_screen_brightness` | Set brightness from 0–100% |
| `set_auto_brightness` | Turn automatic brightness on or off |
| `set_screen_timeout` | Change how long the screen stays on |
| `set_flashlight` | Turn the flashlight on or off |
| `set_bluetooth` | Turn Bluetooth on or off where Android permits it |
| `set_app_lock` | Configure Companion App lock behaviour |
| `set_persistent_connection` | Change Companion App persistent-connection mode |
| `set_wake_word_detection` | Turn Assist wake-word detection on or off |

### Location, sensors and Bluetooth features

| Action | What it does |
| --- | --- |
| `request_location_update` | Ask the Companion App for a fresh location |
| `update_sensors` | Ask enabled Companion sensors to update |
| `set_high_accuracy_mode` | Change high-accuracy location mode |
| `set_high_accuracy_interval` | Change its update interval |
| `set_ble_transmitter` | Turn the Companion BLE transmitter on or off |
| `configure_ble_transmitter` | Change BLE transmitter settings |
| `set_ble_advertise_mode`, `set_ble_transmit_power` | Set BLE enum values with friendly selectors |
| `set_ble_uuid`, `set_ble_major`, `set_ble_minor`, `set_ble_measured_power` | Set typed iBeacon identity/calibration values |
| `set_beacon_monitor` | Turn beacon monitoring on or off |

### Alarms and timers

| Action | What it does |
| --- | --- |
| `set_alarm` | Create an alarm |
| `dismiss_alarm` | Dismiss an alarm |
| `snooze_alarm` | Snooze the currently ringing alarm |
| `show_alarms` | Open the alarm screen |
| `set_timer` | Start a timer |
| `dismiss_expired_timers` | Dismiss expired timers |
| `show_timers` | Open the timer screen |

### Notifications

| Action | What it does |
| --- | --- |
| `notify` | Send a normal Android notification |
| `notify_urgent` | Send a high-priority message with a bounded offline delivery window |
| `prompt` | Send a notification with custom buttons |
| `ask_yes_no` | Send a Yes/No notification |
| `ask_choice` | Send a notification with up to three choices |
| `ask_text` | Ask for one or more text replies |
| `ask_and_wait` | Return the first answer or a timeout to the calling script |
| `test_phone` | Measure the round trip of a confirmed notification |
| `notify_progress` | Create or update a tagged progress notification |
| `notify_image` | Send an image attachment |
| `notify_live_update` | Start or update an Android 16 Live Update |
| `notify_until_acknowledged` | Repeat a notification until acknowledged |
| `list_active_alerts` | List unacknowledged alerts, phones and IDs |
| `stop_notify_until_acknowledged` | Stop by group ID, session ID or recipients and tag |
| `stop_all_alerts` | Stop and clear all managed alerts across all phones |
| `clear_notification` | Clear a tagged notification |
| `remove_notification_channel` | Remove an Android notification channel |

### Open, launch and share

| Action | What it does |
| --- | --- |
| `open_url` | Open a web address |
| `open_entity` | Open a Home Assistant entity |
| `open_webview` | Open a Companion App page or entity |
| `show_map` | Show a location on a map |
| `navigate_to` | Request directions using a supported provider |
| `share_text` | Open Android's share UI with text |
| `share_url` | Open Android's share UI with a URL |
| `dial_number` | Open the dialler with a number filled in |
| `compose_sms` | Open an SMS editor |
| `compose_email` | Open an email editor |
| `create_calendar_event` | Open a new calendar event |
| `web_search` | Start a web search |
| `launch_app` | Open an Android app |
| `open_settings` | Open a selected Android settings page |
| `open_app_settings` | Open settings for a selected app |
| `open_camera` | Open the still camera |
| `open_video_camera` | Open the video camera |

Actions such as `dial_number`, `compose_sms`, `compose_email`, and `create_calendar_event` **open the appropriate Android screen**. They do not automatically place a call, send the message, send the email, or save the calendar event.

### Removed kiosk actions

The eight deprecated `kiosk_*` actions were iOS-only and have been removed.
Replace these steps before upgrading. The raw action continues to reject them.

For Android displays, use the supported brightness, volume, screen, and Companion page
actions. See Companion's [Android Home App](https://companion.home-assistant.io/docs/integrations/android-home-app/)
for its launcher features.

### Advanced actions

For use cases that need Android intent details:

- `launch_activity`
- `send_broadcast_intent`
- `send_command`

You can also use `check_device` to inspect whether Home Assistant can correctly resolve a selected Android device.

For the complete command-by-command implementation list, see [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md).

## Permissions and Android limitations

Not every Android command is allowed automatically. Some require a one-time permission on the phone, and some behave differently depending on Android version or manufacturer.

A common pattern is:

1. Run the action once.
2. The Companion App opens or shows a notification asking for permission.
3. Grant the requested Android permission.
4. Run the Home Assistant action again.

| Feature | Requirement or limitation |
| --- | --- |
| Ringer, DND and some volume controls | Notification Policy access may be required. Ringer changes can also affect DND. |
| Bluetooth | Direct Bluetooth toggling is only supported on Android versions where the Companion App and Android permit it. |
| Flashlight | Camera permission |
| Brightness and screen timeout | Modify system settings permission |
| Opening webviews, apps or activities | Display over other apps may be required |
| Alarms and timers | A compatible clock app must support the requested Android action |
| Media control | Notification access and an active media session. Enable the Media session sensor for automatic app selection. |
| Wake word detection | Home Assistant must be the default digital assistant and microphone access is required |
| Location | Appropriate location/background permissions; updates are best-effort |
| BLE and beacon monitoring | Relevant Companion sensors/settings and Android Bluetooth permissions |
| App lock | A supported biometric or device credential |
| Notification channels | Android 8 or newer |
| Speak/TTS | Playback depends on Android audio state, TTS engine and Companion settings |

Android 15 and newer place additional restrictions on Do Not Disturb changes. Android also increasingly restricts direct control of system features such as Bluetooth.

Device manufacturers can add their own battery or background-execution restrictions.

## Notifications

### Choose recipients

Pick one or more devices, or open **People and areas** in the notification action. These options work for notifications, questions, receipt tests and clearing or stopping tagged notifications. Device commands such as `find_phone` still require `device_id`.

| Field | How the recipient list is built |
| --- | --- |
| `device_id` | Use one Mobile App device ID or a list of IDs. |
| `person_entity_id` | Use a person such as `person.alex` or a list. A person’s linked Companion trackers take precedence. Without those trackers, the integration uses their HA user’s Android registrations that are not assigned to a person by a tracker. |
| `area_id` | Use the registry areas assigned to Android devices. A phone’s current location does not change its assigned area. |
| `home_only` | Filter the whole selection to devices linked to people currently in the `home` state. Used alone, this selects everyone home. If nobody qualifies, configured alert backups are contacted immediately. Otherwise the script continues without sending. |

Recipients are combined and deduplicated when the action runs. Without alert backups, an invalid selection or no linked person raises an error. If linked people are away or their presence is unknown, a home-only send with no eligible recipients returns `status: no_recipients` and `devices: []` where responses are supported. Check person and tracker links before sending private information, especially on shared accounts. Repeat sessions keep the original device selection.

### Ask and use the first reply

```yaml
alias: Ask whoever is home
sequence:
  - action: android_device_control.ask_and_wait
    data:
      home_only: true
      title: Parcel
      message: Can you bring the parcel inside?
      timeout: "00:02:00"
    response_variable: answer
  - if: "{{ answer.status == 'answered' and answer.action_id == 'yes' }}"
    then:
      - action: persistent_notification.create
        data:
          message: "Accepted on device {{ answer.device_id }}"
```

`ask_and_wait` requires a response variable. Choose `answer_type: yes_no` (default), `text` or `choice`. For `choice`, provide one to three `choices` with `id` and `title`. Answers include `status: answered`, `action_id`, `device_id`, `session_id`, `group_id`, `tag` and, for text, `response_text`. A wait defaults to one minute and is limited to one hour. A timeout returns `status: timeout`. With nobody home a home-only question returns `status: no_recipients` immediately. An integration unload can return `status: cancelled`. Waiting scripts do not survive a Home Assistant restart.

Use `channel`, `importance` and appearance options just as for other questions. A waiting question requests delivery confirmation by default. On timeout, `answer.received` is true if at least one Companion receipt arrived. Cloud push can queue the question for the remaining wait. The script deadline still applies if the notification arrives late. Check `answer.devices` for each phone’s `dispatched`, `received` and `latency_ms`. A failed send has `dispatched: false`, an `error` and a null receipt status. If every dispatch fails, the action raises an error. A missing receipt is inconclusive. A receipt says nothing about whether anyone read the message. Disable receipts with `confirm_delivery: false` to get `null` for the receipt status.

To send a question without blocking a script, use `ask_yes_no`, `ask_choice`, `ask_text` or `prompt`. Turn on `first_response_wins` to accept one reply and request cleanup on every selected device. Otherwise, each target can respond independently. Keep YAML IDs such as `"yes"` and `"no"` quoted.

### Delivery and presentation

Where supported, **Confirm delivery** requests a receipt. The `android_device_control_notification_received` event contains `device_id`, `tag` and a per-send `session_id`. It confirms receipt by Companion. Display, sound and a person reading the notification are separate outcomes. Correlation metadata is retained for up to 24 hours.

Expand **Appearance, timing and extra data** for tap destinations (`click_action`), `group`, `color`, `icon`, `persistent`, `alert_once` and a `countdown`. Supply a tag for a persistent notification. A countdown sets a relative `when` and `chronometer` automatically. Alternatively supply `when` in Unix seconds, or use `when_relative: true` for a signed offset in seconds. `timeout` on an ordinary notification controls dismissal in seconds.

Companion treats certain exact messages as commands. Notifications, questions and repeating alerts reject reserved messages such as `clear_notification`, `remove_channel`, `request_location_update`, `TTS` and `command_screen_on`. When displaying a templated value, add a label such as `Status: {{ value }}`. Use the dedicated action to send a command.

Additional Companion fields go in the nested `data` object. Typed options take precedence. The integration reserves fields used for routing, commands, actions, confirmations, tags and managed progress. Cloud push strips unrecognized keys. For `importance: low` or `min`, choose a dedicated channel to protect the shared General channel.

**Show in Android Auto** requests Companion’s `car_ui` behavior. On Android 12+, **Require device unlock** sets `authenticationRequired` for a button. This is a device UI safeguard. Use `prompt.actions` for an advanced list of buttons. Existing `ask_choice.choices` YAML takes precedence over the friendly label and ID fields.

### Text replies, progress and Live Updates

```yaml
action: android_device_control.ask_text
data:
  device_id: YOUR_DEVICE_ID
  title: Dinner
  message: What should I order?
  reply_label: Reply
  require_unlock: true
```

Replies emit `android_device_control_notification_action` with `action_id: reply` and
`response_text`. By default the question closes after one reply. Set `allow_multiple_replies: true` on `ask_text` to keep replying for up to 24 hours. Every submitted reply fires an event, including repeated text. This option cannot be combined with `first_response_wins`. Use an explicit tag if you want to close it earlier with `clear_notification`.

```yaml
action: android_device_control.notify_progress
data:
  device_id: YOUR_DEVICE_ID
  title: Backup
  message: Uploading 6 of 32 files
  tag: backup
  current: 6
  maximum: 32
```

Use the same tag for updates. Progress and Live Updates default to `alert_once: true`. Use `current: -1` to remove the progress bar. Set `indeterminate: true` without current/maximum when
the amount is unknown. To send an attachment, use `notify_image` with `image` set to an
HTTP(S), `/media/local`, `/local`, camera-proxy, or image-proxy path. Home Assistant
does not fetch the file first.

```yaml
action: android_device_control.notify_live_update
data:
  device_id: YOUR_DEVICE_ID
  title: Washing machine
  message: Rinsing
  tag: washer
  current: 1
  maximum: 2
  critical_text: 50%
  icon: mdi:washing-machine
```

Live Updates require a current compatible Companion App and Android 16+. Dispatch
requests the update. Android decides whether it can be displayed or promoted. Live Update tags must be
1–64 letters, numbers, hyphens, or underscores.

### Normal notification

```yaml
action: android_device_control.notify
data:
  device_id: YOUR_DEVICE_ID
  title: Washing machine
  message: The washing machine has finished.
```

### Urgent notification

`notify_urgent` requests high priority. If the phone is offline, cloud push can hold the message for one hour by default. Change that window with `expires_after` on either `notify_urgent` or `notify`. Ordinary notifications otherwise keep the push provider's default. Use a duration from one second to 28 days. `timeout` controls how long a notification stays visible **after** it arrives.

```yaml
action: android_device_control.notify_urgent
data:
  device_id: YOUR_DEVICE_ID
  title: Water leak
  message: Check the utility room.
  tag: water-leak
  expires_after: "02:00:00"
```

This does **not** override Android's notification-channel settings, force maximum volume, or bypass manufacturer restrictions.

### Yes/No or choice notifications

```yaml
action: android_device_control.ask_yes_no
data:
  device_id: YOUR_DEVICE_ID
  title: Garage
  message: Close the garage door?
```

For custom buttons, supply up to three choices.

```yaml
action: android_device_control.ask_choice
data:
  device_id: YOUR_DEVICE_ID
  title: Destination
  message: Where should I navigate?
  choices:
    - id: home
      title: Home
    - id: work
      title: Work
```

### Automation triggers

In the automation editor, search for **Android Device Control**. Each trigger accepts optional device and tag filters. Answers can filter by `action_id`. Expiry can filter by `reason`.

| Trigger | YAML key | Existing event bus name |
| --- | --- | --- |
| Phone button pressed or reply sent | `android_device_control.notification_action` | `android_device_control_notification_action` |
| Notification received | `android_device_control.notification_received` | `android_device_control_notification_received` |
| Alert stopped or replaced | `android_device_control.notification_ended` | `android_device_control_notification_ended` |
| Alert snoozed | `android_device_control.notification_snoozed` | `android_device_control_notification_snoozed` |
| Alert acknowledged | `android_device_control.notification_acknowledged` | `android_device_control_notification_acknowledged` |
| Alert expired | `android_device_control.notification_expired` | `android_device_control_notification_expired` |

The editor triggers expose `trigger.device_id`, `trigger.tag`, `trigger.session_id` and event-specific fields such as `trigger.action_id` or `trigger.response_text`. Raw event automations can continue to read `trigger.event.data`. See the [complete notification examples](docs/NOTIFICATION_EXAMPLES.md).

### Repeat until acknowledged

`notify_until_acknowledged` sends a notification immediately and then repeats it until the user acknowledges it or the configured attempt limit is reached.

By default it sends at minutes 0, 5, 10, 15 and 20. If there is no acknowledgement after the final interval, the alert expires around minute 25. **The final notification stays on the phone** unless you opt into clearing it.

```yaml
action: android_device_control.notify_until_acknowledged
data:
  device_id: YOUR_DEVICE_ID
  title: Freezer door
  message: Please check and acknowledge.
  tag: freezer-door
  repeat_interval:
    minutes: 5
  max_attempts: 5
```

By default, each cloud push can wait until the next repeat. The final notification can queue for one hour unless a clear is scheduled. Use `expires_after` to set a delivery window from one second to 24 hours. An attempt can never queue beyond the next repeat or a scheduled clear. With `clear_on_expiry: false`, a longer window lets the final alert reach a reconnecting phone while the button is still valid. This does not delay the expiry event or add repeats.

Omit `tag` to get a new tag for each alert. A parcel notification then leaves a water leak alert running. Set an explicit tag when a new message should replace an older one. The action returns `tag` and `group_id` for this call and a `session_id` for each dispatched device. An immediate backup can replace a ringing backup from the same tagged selection. If you omit the tag, save the action response or use `list_active_alerts` to find the ID.

Use `stop_notify_until_acknowledged` to stop repeats and request a clear. If a newer question owns the same device and tag, Stop leaves it alone. Use `clear_notification` to dismiss that question explicitly. The same applies to a notification that HA no longer tracks, including one over 24 hours old.

Up to 100 repeating alerts can be active across all devices, including first sends in progress. At the limit, replacing an existing device and tag still works. A new alert returns a dispatch error before sending to that device.

```yaml
action: android_device_control.stop_notify_until_acknowledged
data:
  device_id: YOUR_DEVICE_ID
  tag: freezer-door
```

To stop everyone who received the alert, supply just its `group_id`. Use just `session_id` for one phone. When supplying recipients you **must include a tag**, even for a single alert. This matches the saved selection (including people who left home) or phones that match the selection now. For example, stop Sam by person even if the original alert went to Sam and Alex. Stopping or replacing the last primary ends its backups. The stopped or replaced event fires per phone with `reason` set to `stopped` or `replaced`, plus the tag, device, session and group IDs and attempt count. Use `stop_all_alerts` without fields only when every managed alert should end.

```yaml
action: android_device_control.list_active_alerts
data: {}
response_variable: outstanding
```

`outstanding.alerts` lists one entry per phone with its device name and ID, tag, group and session IDs, attempts, status, next attempt and deadline in UTC. `outstanding.count` counts these entries, including retained buttons after expiry. This is the integration's view of unanswered alerts. It cannot see the phone's notification tray. Titles, messages and action tokens are excluded.

The acknowledgement event fires as soon as the integration retires the alert, before waiting for phone cleanup. An acknowledgement clears that device’s alert. With `first_response_wins: true` it also stops and clears the others. Replacing a device’s notification with the same tag retires its previous session. Keep unrelated tags distinct.

- **Snooze** adds a second button when you set `snooze_duration` (one minute to one hour). For example, `snooze_duration: "00:10:00"` displays “Remind me in 10 min”. Override the label with `snooze_label`. It clears this phone's notification, schedules the next attempt from the tap and shifts the remaining schedule. Other phones continue independently. The button appears only while another attempt remains. Each issued button works once while the alert is active. If the last push was missed, an earlier unused button can request one additional reminder even after expiry. This works only if HA retained the alert and the reminder is due within 24 hours of the first send. It does not restart escalation, repeat speech or fire a second expiry event. After a full restart, already expired alerts use “A snoozed alert needs attention” because HA has discarded their message text. The snooze event includes `snoozed_until` in UTC.
- **Expiry** fires once per device with `reason`, `attempts`, `tag`, `device_id` and `session_id`. Reasons are `attempts_exhausted`, `deadline_reached` and `restart`. A retained button can still acknowledge within 24 hours of the first attempt. Set `clear_on_expiry: true` to request removal at the end of the schedule.
- **Recovery during a send** saves button identities before dispatch. If a script is cancelled mid-send (for example by `mode: restart`), HA may have no delivery result. It keeps the possible acknowledgement button for up to 24 hours without repeating the cancelled send. A previously confirmed owner of the same tag takes precedence. A reported failure also preserves that owner unless a matching alert takes over as described below. If Home Assistant stops while a send is in flight, it treats the newest send as potentially delivered. It does not replay the initial message or a repeat already recorded for dispatch. A shutdown between recording and sending can therefore skip that attempt. With resumption enabled, backup phones still waiting to send join the remaining schedule on restart. Script waits are temporary and do not resume.
- **Reload** preserves active schedules in memory, including when HA reloads after a device is re-enabled. A full **restart** normally ends repeats and reports `restart`. A pending snooze saves its schedule and uses generic reminder text after a restart unless you enable resumption. There is no automatic clearing at startup. Set `resume_after_restart: true` to resume at the current slot, skip missed retries and keep the original deadline. This saves the title, message and repeat options in HA storage until the repeats end.
- **Escalation** can change the final repeat’s channel with `escalation_channel` or speak the message at maximum alarm volume with `escalation_speech: true`. These options need at least two attempts. Speech is limited to primary phones.
- **Backup recipients** join the same alert. Open **Escalation** to configure them, the final channel and speech. Select `backup_person` or `backup_device_id`. They receive the original message and acknowledgement button on the last repeat by default. Set `backup_after: 2` to include them starting with attempt three. If no primary qualifies or every primary dispatch fails, backups start immediately with the full schedule, regardless of `home_only`. The response includes `escalated: true` and an `escalation_reason` of `no_recipients` (presence filter), `unlinked` (missing person or phone association), `unavailable` (unresolved devices) or `dispatch_failed`. HA logs a warning for selection and registration errors. If one primary send fails while another primary or backup has a live alert, HA can retry the failed phone on the remaining original attempts. When resending the same explicit tag to the same selection, a successful sibling send allows the new schedule to replace the older primary alert. A changed owner or an explicit stop during dispatch prevents that takeover. Failed backup sends also retry while attempts remain. Check `retry_scheduled` on failed device results. For shared alerts the first acknowledgement cancels pending retries. Independent phones still answer separately. A cloud service accepting a push counts as dispatch even if the phone is offline. In that case the normal backup threshold applies. One acknowledgement clears the whole group automatically. [See the complete example](docs/NOTIFICATION_EXAMPLES.md#escalate-to-another-person). Use the [escalation blueprint](blueprints/automation/escalate_android_alert.yaml) for a separate, differently worded message after expiry.

If HA cannot read the session file, the integration preserves it and retries in the background. Actions that depend on saved sessions return an error until a read succeeds. A one-off urgent notification still dispatches independently with a separate tag and no receipt tracking. The response includes `session_tracking: false` and the actual tag.

The integration stores bounded routing and session metadata, including webhook IDs, for up to 24 hours. Regular prompt text and replies are excluded from this file. Removing the integration deletes the session file. Independently, Home Assistant logs, traces and backups may retain data.

## Find phone

`find_phone` is designed for the familiar "where did I leave my phone?" use case.

By default it:

- sends an audible notification immediately;
- repeats every 15 seconds;
- stops after 10 attempts if not stopped earlier;
- adds a **Stop ringing** button; and
- can stop automatically when the phone is unlocked.

Basic use:

```yaml
action: android_device_control.find_phone
data:
  device_id: YOUR_DEVICE_ID
```

You can change the repeat behaviour:

```yaml
action: android_device_control.find_phone
data:
  device_id: YOUR_DEVICE_ID
  max_attempts: 20
  repeat_interval:
    seconds: 12
```

Or send only one attempt:

```yaml
action: android_device_control.find_phone
data:
  device_id: YOUR_DEVICE_ID
  repeat: false
```

### Maximum-volume TTS

As an alternative to the ringtone notification, Find Phone can use text to speech. Companion temporarily raises the alarm stream to maximum, speaks the message, and restores the previous volume.

```yaml
action: android_device_control.find_phone
data:
  device_id: YOUR_DEVICE_ID
  sound_mode: tts
  message: Finding phone
```

To stop an active session:

```yaml
action: android_device_control.stop_find_phone
data:
  device_id: YOUR_DEVICE_ID
```

### Faster automatic stop when unlocked

For the quickest unlock detection, configure Android's `USER_PRESENT` broadcast on each target phone:

1. Open the **Home Assistant Companion App**.
2. Go to **Manage Sensors → Last Update Trigger → Intent**.
3. Add:

   ```text
   android.intent.action.USER_PRESENT
   ```

4. Force-stop and reopen the Companion App.

If you do not configure this, Find Phone still works. The integration can use the Companion App's **Keyguard Locked** sensor as a fallback when available, and the **Stop ringing** button is always available.

Find Phone sessions are held in memory. Restarting Home Assistant stops future attempts. Natural exhaustion clears the integration notification. Cleanup stops Companion speech only for a known speech session.

If you set both `flashlight: true` and `turn_off_flashlight: true` on `find_phone`, the integration requests flashlight off when a session that dispatched the on command ends normally. Companion cannot report whether the light was already on. This can switch off a light someone was using. No automatic cleanup is sent during shutdown. You can explicitly pass `turn_off_flashlight: true` to `stop_find_phone` even after a restart.

Screen wake preserves Companion’s **Keep screen on** setting. When using `turn_screen_on` directly, omit `keep_screen_on` to wake only, set it to `true` to enable the preference or set it to `false` to reset it.

## Open, share and send things to your phone

These friendly actions use Companion's activity command. Enable **Notification commands**
and grant **Display over other apps** access for launches from the background. The
receiving Android app must be installed and able to handle the requested activity.

These actions are useful when you want an automation to put something directly in front of you on the phone.

### Open a URL

```yaml
action: android_device_control.open_url
data:
  device_id: YOUR_DEVICE_ID
  url: "https://www.home-assistant.io/"
```

### Open a Home Assistant entity

```yaml
action: android_device_control.open_entity
data:
  device_id: YOUR_DEVICE_ID
  entity_id: light.kitchen
```

### Navigate somewhere

```yaml
action: android_device_control.navigate_to
data:
  device_id: YOUR_DEVICE_ID
  location: Dublin Airport
  provider: google_maps
  travel_mode: driving
```

Coordinates can also be used:

```yaml
action: android_device_control.navigate_to
data:
  device_id: YOUR_DEVICE_ID
  latitude: 53.4264
  longitude: -6.2499
  provider: waze
```

The default provider lets Android choose a suitable map app. Google Maps and Waze can be selected explicitly.

### Share text

```yaml
action: android_device_control.share_text
data:
  device_id: YOUR_DEVICE_ID
  text: "The alarm is armed."
  subject: Home status
```

### Compose an SMS

```yaml
action: android_device_control.compose_sms
data:
  device_id: YOUR_DEVICE_ID
  recipient: "+3531234567"
  message: "On my way"
```

This opens the message for the user to review and send.

### Compose an email

```yaml
action: android_device_control.compose_email
data:
  device_id: YOUR_DEVICE_ID
  to:
    - person@example.com
  subject: Meeting notes
  body: "Hello from Home Assistant"
```

### Create a calendar event

For `create_calendar_event`, an all-day end date is exclusive. A one-day event on
27 July starts on `2026-07-27` and ends on `2026-07-28`. Timed events accept
timestamps with offsets; timestamps without offsets use Home Assistant's timezone.

### Open an app

Common apps can be selected in the Home Assistant action editor, so you do not normally need to know package IDs.

```yaml
action: android_device_control.launch_app
data:
  device_id: YOUR_DEVICE_ID
  app: com.spotify.music
```

For an app not listed in the selector, choose a custom package and enter its Android package ID.

<details>
<summary>Built-in app package presets</summary>

| App | Package ID |
| --- | --- |
| Home Assistant | `io.homeassistant.companion.android` |
| Google Chrome | `com.android.chrome` |
| Google Maps | `com.google.android.apps.maps` |
| Google Clock | `com.google.android.deskclock` |
| Gmail | `com.google.android.gm` |
| Google Calendar | `com.google.android.calendar` |
| Google Photos | `com.google.android.apps.photos` |
| YouTube | `com.google.android.youtube` |
| YouTube Music | `com.google.android.apps.youtube.music` |
| Spotify | `com.spotify.music` |
| Netflix | `com.netflix.mediaclient` |
| Plex | `com.plexapp.android` |
| WhatsApp | `com.whatsapp` |
| Facebook | `com.facebook.katana` |
| Facebook Messenger | `com.facebook.orca` |
| Instagram | `com.instagram.android` |
| Reddit | `com.reddit.frontpage` |
| Discord | `com.discord` |
| Telegram | `org.telegram.messenger` |
| Microsoft Teams | `com.microsoft.teams` |
| Microsoft Outlook | `com.microsoft.office.outlook` |
| Microsoft Edge | `com.microsoft.emmx` |
| Waze | `com.waze` |
| Amazon Prime Video | `com.amazon.avod.thirdpartyclient` |
| Disney+ | `com.disney.disneyplus` |
| Firefox | `org.mozilla.firefox` |
| VLC | `org.videolan.vlc` |
| Google Drive | `com.google.android.apps.docs` |
| Google Keep | `com.google.android.keep` |
| Google Messages | `com.google.android.apps.messaging` |
| Google Phone | `com.google.android.dialer` |

</details>

The Companion App does not expose a complete installed-app list to Home Assistant, so the integration cannot automatically build the selector from every app installed on the phone.

## Alarms and timers

Alarm and timer actions use Android’s standard alarm-clock interface. When dismissing by time, a time like `"00:30:00"` sends hour zero with AM to distinguish it from noon. Different clock apps may interpret the intent differently.

This means Android can normally choose a compatible clock app. You can also explicitly target Google Clock or provide another compatible package.

### Set a weekday alarm

```yaml
action: android_device_control.set_alarm
data:
  device_id: YOUR_DEVICE_ID
  alarm_time: "07:30:00"
  label: Work
  repeat:
    - monday
    - tuesday
    - wednesday
    - thursday
    - friday
  skip_ui: true
```

`skip_ui: true` asks the clock app to create the alarm without showing a confirmation screen. The receiving clock app controls whether that request is honoured.

### Set a timer

```yaml
action: android_device_control.set_timer
data:
  device_id: YOUR_DEVICE_ID
  duration:
    minutes: 10
  label: Pasta
```

The integration supports whole-second timers from 1 second to 24 hours. For a ten-minute timer you can also use `duration: 600` or `duration: "00:10:00"`. Duration fields accept standard Home Assistant formats, subject to the limits of each action.

Compatibility varies between Android versions and clock apps. See [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md) for detailed support information.

## Speaking on a device

`speak` uses the official Companion App text-to-speech notification support.

```yaml
action: android_device_control.speak
data:
  device_id: YOUR_DEVICE_ID
  message: The washing machine has finished.
  playback_mode: normal
```

Playback modes include:

- **normal** — use the normal media/music stream;
- **alarm** — use the alarm stream;
- **alarm_max** — temporarily raise the alarm stream to maximum and let Companion restore it after playback.

Home Assistant can confirm dispatch, but Android audio state, TTS-engine availability, Companion settings, and device restrictions can still prevent speech.

## Checking device compatibility

### Test delivery

```yaml
action: android_device_control.test_phone
data:
  device_id: YOUR_DEVICE_ID
  timeout: 20
response_variable: phone_test
```

**Test my phone** sends a short-lived high-priority notification. Use `phone_test.devices[0].status` to distinguish `received`, `timeout`, `cancelled` and `error`. Each result includes `received` and `latency_ms`. Latency is null without a receipt. The default wait is 20 seconds. The phone notification requests dismissal after 10 seconds. An absent receipt can mean a delayed or missing return event.

### Inspect registration without sending

If an action is not working, `check_device` can confirm whether Home Assistant can correctly resolve the selected Companion App registration.

```yaml
action: android_device_control.check_device
data:
  device_id: YOUR_DEVICE_ID
response_variable: android_check
```

It reports information such as:

- the matched Mobile App registration;
- Android/app metadata available to Home Assistant;
- push availability;
- notification-target availability; and
- known compatibility observations.

It does **not** contact the phone or prove that a particular Android permission has been granted.

## Advanced Android actions

Most users can stop reading here.

The actions in this section are for Android features that are not covered by the friendly actions above.

### Launch an Android activity

`launch_activity` exposes Android's activity-intent system.

Example:

```yaml
action: android_device_control.launch_activity
data:
  device_id: YOUR_DEVICE_ID
  intent_action: android.intent.action.SEND
  mime_type: text/plain
  structured_extras:
    - name: android.intent.extra.TEXT
      type: string
      value: "Hello, café"
```

Structured extras support:

- `string`
- `boolean`
- `integer`
- `long`
- `float`
- `double`
- `integer_list`

Raw extras remain available for compatibility, but raw and structured extras cannot be used together.

### Send a broadcast intent

```yaml
action: android_device_control.send_broadcast_intent
data:
  device_id: YOUR_DEVICE_ID
  package_name: com.urbandroid.sleep
  intent_action: com.urbandroid.sleep.alarmclock.ALARM_STATE_CHANGE
  extras: alarm_label:work,alarm_enabled:false
```

Use the receiving app’s documented broadcast action and package. Companion supports an optional class and extras for broadcasts. Its URI and MIME fields only apply to `launch_activity`.

### Raw Companion command

`send_command` is an escape hatch for supported Companion App commands that do not yet have a dedicated friendly action.

```yaml
action: android_device_control.send_command
data:
  device_id: YOUR_DEVICE_ID
  command: command_future_feature
  data:
    command: turn_on
```

Prefer a dedicated Android Device Control action whenever one exists. Dedicated actions provide Home Assistant selectors, validation, and clearer errors.

## Troubleshooting

### Download diagnostics

Open **Settings → Devices & services → Android Device Control**. In the integration entry’s three-dot menu select **Download diagnostics**. The report includes the integration version, counts of registrations and push readiness, dashboard configuration counts, notification storage health and session totals. It makes no requests to your phones. The integration leaves out names, device IDs, webhooks, notification text, tags, replies, credentials and location. Review the full Home Assistant download before sharing it with a bug report.

### I cannot see Android Device Control when adding an integration

Make sure you:

1. installed the integration files after adding the repository to Marketplace or HACS;
2. restarted Home Assistant after installation; and
3. are using Home Assistant 2026.7.2 or newer.

### Setup says it cannot find an Android device

Open the official Home Assistant Companion App on the Android device and make sure it is connected to the same Home Assistant server.

The integration only targets Android devices registered through Home Assistant's **Mobile App** integration.

### My device is listed, but an action does nothing

Check:

1. push notifications are enabled for the Home Assistant Companion App;
2. notification commands are enabled in Companion App settings;
3. the action's required Android permission has been granted;
4. the Android version supports the requested feature; and
5. battery/background restrictions from the device manufacturer are not blocking the Companion App.

Try running the action manually from a simple script while testing.

### The command appears as an ordinary notification

This usually means the Companion App could not process the command. Common causes are:

- notification commands are disabled;
- a required value is invalid or missing; or
- the Android/Companion version does not support the requested command.

Using the dedicated Android Device Control action instead of `send_command` is recommended because it validates known fields before sending.

### Home Assistant says there is no Mobile App notification target

Check that Companion notifications are enabled and the registration is loaded. Run `check_device` for the specific phone. Two registrations can share a name. The integration uses the matching Mobile App webhook if a unique named service is unavailable. Distinct registration names make troubleshooting easier.

### My device is a Wear OS watch

Identifiable Wear OS registrations support basic notifications, clearing a tag, speech, sensor updates and supported BLE commands. The integration rejects phone-only commands, questions and confirmed delivery on these watches. Detection uses reported model and app metadata, so some watch builds can go unrecognized.

### One phone failed in an action targeting several devices

Each selected device is validated before sending. Once sending begins, devices are handled independently.

Valid targets are attempted independently. If at least one succeeds, ordinary command
actions finish and log a warning naming failed devices and their reasons. Check
**Settings → System → Logs**. Response-capable notification/share actions also return
per-device results when a response variable is requested.

If every target fails, most actions raise an error. `test_phone` returns per-device errors. A single invalid target normally retains its
specific explanation, such as missing push support or a missing Mobile App registration.

### Find Phone does not stop immediately

A notification sound that Android has already started may continue briefly after its notification is cleared.

TTS mode can usually be stopped more directly through the Companion App's TTS support.

### Debug logging

For deeper troubleshooting, enable debug logging for:

```text
custom_components.android_device_control
```

Debug logging records device resolution and command names, but does not log arbitrary intent extras or raw payload contents.

## Technical details

Android Device Control does not add a new protocol or install a second Android app.

Under the hood it uses the Android notification-command support already provided by the official Home Assistant Companion App:

```text
Automation or script
        ↓
Android Device Control action
        ↓
Validate selected Home Assistant device
        ↓
Existing Mobile App notification target
        ↓
Official Home Assistant Companion App
        ↓
Android
```

The integration resolves the selected Home Assistant device through its Mobile App registration and rechecks the route at dispatch.

This avoids relying on name matching and helps prevent accidentally targeting a different device with a similar name.

For multi-device actions, each target is resolved and sent independently. A stale or failing target does not block valid devices, and notification actions can return per-device dispatch status. `ask_and_wait` returns a single answer, timeout, cancellation or empty home selection.

### Brightness

The friendly `set_screen_brightness` action accepts **0–100%** and converts it to Android's 0–255 brightness scale.

Existing YAML using the older raw `level: 0..255` form remains supported for backwards compatibility, but new automations should use `brightness`.

### Audio stream volume

```yaml
action: android_device_control.set_volume
data:
  device_id: YOUR_DEVICE_ID
  stream: media
  percentage: 50
```

Use exactly one of `level` (an absolute Android volume step) or `percentage` (a whole number from 0 to 100). Percentage mode requires the matching enabled Companion volume sensor with a valid current reading and `min` and `max` attributes. The integration scales each phone separately and rounds to the nearest step. For a call stream with a minimum of 1, 0% requests level 1. Use `level` when a sensor is unavailable.

### Control media without choosing an app

Enable **Media session** in Companion and grant notification access. Sensor updates can be about 15 minutes apart, so a recent app switch may leave the wrong app selected. Set `app` or `package_name` when targeting a specific player. Leave both `app` and `package_name` blank. Each target uses its own sensor to find one playing app. If none are playing, one paused app can be selected. A missing, disabled or ambiguous sensor cannot select an app. Choose an explicit `app` or `package_name` in that case.

```yaml
action: android_device_control.media_control
data:
  device_id: YOUR_DEVICE_ID
  media_command: pause
```

### Intent/provider behaviour

`dial_number` also accepts dial codes. Quote a value such as `phone_number: "*100#"` in YAML. This opens Android's dial screen with `ACTION_DIAL`. The integration does not request a direct call. Dialler and carrier support for codes varies.

`show_map` and `navigate_to` preserve coordinate precision, including small decimal values. `navigate_to` can use Android’s standard map handling, Google Maps, or Waze. `compose_sms` encodes spaces as `%20` and literal plus signs as `%2B`. The receiving app controls how it renders the text.

The generic/default option opens the destination using a suitable Android handler. Google Maps and Waze can explicitly request navigation using their public interfaces.

Camera actions open a camera app. They cannot remotely capture a photograph or return media to Home Assistant.

### Delivery versus execution

A successful Home Assistant action means the request was handed to Home Assistant's Mobile App notification system.

In action responses, `dispatched: true` means the underlying notify action returned.
Mobile App can catch and log remote transport failures, including timeouts or rate
limits, so this does not prove that the cloud accepted the request. Where supported,
use `confirm_delivery: true` and the receipt event for evidence that Companion received
the notification. Receipt still does not prove display or execution.

It does **not** prove that:

- push reached the phone immediately;
- Android accepted the command;
- a required permission was granted;
- an opened activity completed its task; or
- a notification was visibly displayed.

For actionable notifications, a returned button event is evidence that the user actually pressed that button.

## Development

Install test requirements and run the local checks:

```bash
python -m pip install -r requirements_test.txt
ruff format --check .
ruff check .
pytest
```

The repository also runs HACS validation and hassfest in GitHub Actions. The current-HA job adds one Node.js test of the official Android push relay. To include it locally, follow the pinned download and SHA-256 verification in [test.yml](.github/workflows/test.yml) and set `ADC_RELAY_PATH` to the verified `relay.cjs` file. The relay test runs offline after download. The same job also opens [the Find phone card test](tests/find_phone_card.html) in headless Chrome. To run it locally, open that HTML file in a browser and check that it displays `PASS`.

Tests run against both the minimum and current stable Home Assistant, with a weekly
compatibility run between code changes. The Release workflow runs those checks plus
HACS/hassfest and the [Android emulator end-to-end suite](e2e/android/README.md)
before publishing. PRs run one pinned Android 15 job. The weekly Android 16 job uses the latest stable Companion APK and exercises Live Updates. Tests initialize Home Assistant before importing its
validation library, matching server startup on current versions.

Implementation and protocol behaviour are based on:

- [Home Assistant Companion App notification commands](https://companion.home-assistant.io/docs/notifications/notification-commands/)
- [Home Assistant actionable notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/)
- [Home Assistant critical notifications](https://companion.home-assistant.io/docs/notifications/critical-notifications/)
- [Android sharing guidance](https://developer.android.com/training/sharing/send)
- [Android AlarmClock API](https://developer.android.com/reference/android/provider/AlarmClock)
- [Home Assistant action development guidance](https://developers.home-assistant.io/docs/dev_101_services/)

For the detailed implementation and compatibility inventory, see [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md).

## License

MIT — see [LICENSE](LICENSE).
