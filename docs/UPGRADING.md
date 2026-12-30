# Upgrading Android Device Control

## From 3.0 to 3.1

**Update stop automations before upgrading.** `stop_notify_until_acknowledged` now requires a tag alongside recipients, or a `group_id` or `session_id` on its own. For untagged v3.0 alerts use the previous default tag `android_device_control_acknowledgement` with the phone. For new alerts use the returned IDs or a dedicated stable tag per automation. A tagged stop checks both the saved selection and currently matching phones. Removing the last primary stops its backups. Reserve `stop_all_alerts` and its optional dashboard button for deliberate global cancellation.

A tagged Stop only affects alerts Home Assistant still tracks. To clear a forgotten notification, including one older than 24 hours, use `clear_notification` with the phone and tag. Check the current tag owner first because an explicit clear can dismiss a newer notification.

Urgent notifications now queue in cloud push for one hour by default. Use `expires_after` to choose a different window, or `data: {ttl: 0}` for immediate-only requests. Repeating alerts can queue until their next attempt. The retained final push defaults to one hour. Use `expires_after` to shorten this or let the retained final notification wait longer, up to 24 hours from the first send. Notification clears can queue for up to 24 hours. Review [delivery and tag reuse](COMPATIBILITY.md) if you reuse tags across automations.

A missing alert tag now creates a unique alert. If you rely on the same automation replacing its last alert, give it an explicit `tag`. Existing automations with the old explicit `android_device_control_acknowledgement` tag keep replacing each other until you change or remove that field. Use `list_active_alerts` to look up IDs.

If every linked person is away or unknown, home-only sends return `status: no_recipients` where supported. No linked phones is a configuration error. **Configured backups bypass the primary presence filter** and start immediately if no primary qualifies or every primary dispatch fails. Review backup access to private messages. An unreachable primary can rejoin on the next scheduled attempt. Missing phone associations trigger a warning and `escalation_reason: unlinked`.

Waiting questions request a delivery receipt by default. To avoid these additional Companion receipt events, set `confirm_delivery: false`. Existing answers are unchanged. Questions can queue for the remaining wait. Timeouts now include per-device dispatch errors and receipt status.

The optional dashboard controls attach to each existing Mobile App device and inherit its area. If you have area-based automations, review the new entity associations. Existing selected devices and entity IDs are retained. The cross-device alert count is off until you enable it. Refresh the dashboard after an update to load the versioned Find phone card.

## From 2.x to 3.0

Upgrade in place. Keep your existing Mobile App registrations and Android Device Control entry. You do not need to recreate the integration or map notify services. Dashboard entities are off by default. The [Find phone card](FIND_PHONE_CARD.md) appears in the card picker independently. Refresh your dashboard after upgrading. Existing dashboard layouts stay unchanged.

## Review existing automations

| Look for | Action to take |
| --- | --- |
| `notify_until_acknowledged` | Decide whether an unanswered alert should remain visible. Add `clear_on_expiry: true` for removal when the schedule expires. A reload no longer clears alerts at startup. |
| Alerts that need to survive a restart | Enable `resume_after_restart: true` on **new** alerts. Older sessions lack the message and schedule required for resumption. |
| Progress and Live Updates | The default is `alert_once: true`. Set it to `false` to request repeated alerts. Use a stable tag. |
| Messages from templates | Add a label if the entire message could be a Companion command name. For example, use `Status: {{ value }}`. A saved alert with reserved command text is interrupted on restart and emits expiry reason `restart`. |
| Shared tags | Give unrelated alerts and questions unique tags per device. A successful same-tag replacement or clear invalidates older controls and stops managed repeats. |
| `ask_text` | Default one-shot prompts now request removal after a reply. Enable `allow_multiple_replies` to handle each subsequent text. |
| `prompt.actions` or `ask_choice` IDs | Write `id: "yes"` and `id: "no"`. Also quote `"on"` and `"off"`. YAML booleans in ID fields are rejected. |
| `importance: low` or `importance: min` | Set a dedicated channel name. Both an omitted channel and the shared `General` channel are rejected for these levels. Existing muted channels must be adjusted on the phone. |
| `send_broadcast_intent` | Set `package_name`. Remove `uri` and `mime_type`. Companion ignores these in broadcasts. Use `launch_activity` only if the receiving app documents an activity contract. |
| `turn_screen_on` | Omit `keep_screen_on` to leave the Companion setting unchanged. Set `keep_screen_on: false` explicitly if you used the old wake command to reset it. |
| A Wear OS watch | Check the reported device capabilities. Move phone-only commands, questions and receipt requests to an Android phone or tablet. |
| Urgent notifications, speech and Find Phone | In 3.0.0 an offline phone may miss all three. From 3.1, urgent notifications can queue. Speech and Find Phone remain time-sensitive. |

## Replace removed actions

The following iOS-only actions previously returned an error on Android. Remove their steps from saved scripts, automations and blueprints.

- `kiosk_show_screensaver` and `kiosk_hide_screensaver`
- `kiosk_show_camera` and `kiosk_hide_camera`
- `kiosk_set_brightness` and `kiosk_set_volume`
- `kiosk_reload` and `kiosk_default`

For display or audio adjustments, use `set_screen_brightness` or `set_volume`. For navigation inside Companion, use `open_webview` or `open_entity`. The camera, screensaver and kiosk controls have no direct Android equivalent here.

## Choose a restart policy

The default stores bounded routing metadata for prompts, receipt requests and alert buttons. A config-entry reload carries active schedules in memory. A full restart normally ends repeats and produces an expiry event with reason `restart`. An outstanding snooze saves its reminder schedule and uses generic text after restart unless you opted to save content. The last alert can still be acknowledged for up to 24 hours from the initial dispatch. Existing v2 tokens remain recognizable within that window.

Enable resumption only for alerts whose content may be stored in Home Assistant. The active record includes the title, message, acknowledgement label, channels and repeat options. On restart Home Assistant waits for startup, skips missed slots and uses the original deadline. Content is removed from the active session file when repeating ends. For retained snooze buttons, HA keeps the channel, timing and unused button numbers so a tap can schedule one reminder within the original 24 hours. After a restart, a reminder requested from an expired alert uses generic text even if resumption was enabled. Backups and automation traces have their own retention policies.

Session records live under `.storage/android_device_control.notification_sessions` and include routing identifiers. Treat this file as private. Removing the integration permanently deletes the file. Reloading preserves it.

## Verify the upgrade

1. Run **Check device compatibility** for each phone. If two registrations share a name, check which device IDs and webhooks are mapped before using older hand-written notify actions.
2. Run **Test my phone** and inspect the per-device result. A receipt means Companion reported receiving the message.
3. Try a harmless [question or alert](NOTIFICATION_EXAMPLES.md). Verify your expiry automation with a short interval before relying on it. Android permissions, channels, device power policies and network conditions still affect delivery and sound.
4. Optionally add controls in the integration options. Enable the corresponding Companion audio sensors for reported ringer mode and volume.
