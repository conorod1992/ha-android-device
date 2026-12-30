# Complete notification examples

Use the Home Assistant device selector to replace `YOUR_DEVICE_ID` with a registered Android device ID. Replace example people and areas with your own. The first script handles its answer directly. For the event-based examples, create the receiving automation before running the sending script.

## Wait for an answer in a script

The first person to respond wins. A timeout is a separate outcome, so a missing answer cannot be mistaken for a specific choice.

```yaml
alias: Choose a collection time
mode: single
sequence:
  - action: android_device_control.ask_and_wait
    data:
      home_only: true
      title: Collection
      message: When should I collect the parcel?
      channel: Parcel questions
      importance: high
      answer_type: choice
      choices:
        - id: today
          title: Today
        - id: tomorrow
          title: Tomorrow
      timeout: "00:02:00"
    response_variable: answer
  - action: persistent_notification.create
    data:
      title: Collection
      message: >-
        {% if answer.status == 'answered' %}
          {{ answer.device_id }} chose {{ answer.action_id }}.
        {% elif answer.status == 'timeout' %}
          No answer within two minutes.
          {{ 'Companion confirmed delivery.' if answer.received else 'No receipt arrived.' }}
        {% elif answer.status == 'no_recipients' %}
          Nobody is home.
        {% else %}
          The question was cancelled.
        {% endif %}
```

For a text response use `answer_type: text`, remove `choices` and read `answer.response_text` when the status is `answered`. Use `answer_type: yes_no` for the built-in `"yes"` and `"no"` IDs. A wait ends on reload. Scripts do not resume after a Home Assistant restart.

## Ask a question and inspect the result

Paste this into a script's YAML editor. Its response variable contains one result per
device. Each successful target gets its own opaque `session_id`.

```yaml
alias: Ask my Android phone
mode: parallel
max: 5
sequence:
  - action: android_device_control.ask_yes_no
    data:
      device_id: YOUR_DEVICE_ID
      title: Task reminder
      message: Have you finished the task?
      tag: task-choice
      yes_label: Finished
      no_label: Later
    response_variable: prompt_result
  - action: persistent_notification.create
    data:
      title: Android question sent
      message: >-
        {% for device in prompt_result.devices %}
          {{ device.device_name }}:
          {% if device.dispatched %}
            session {{ device.session_id }}
          {% else %}
            {{ device.error }}
          {% endif %}
        {% endfor %}
```

## Receive button and text replies

Paste this into an automation's YAML editor. The automation is always listening, so
it also catches a fast reply while the sending script is finishing.

```yaml
alias: Handle my Android task replies
mode: parallel
max: 10
triggers:
  - trigger: event
    event_type: android_device_control_notification_action
    event_data:
      device_id: YOUR_DEVICE_ID
      tag: task-choice
actions:
  - action: persistent_notification.create
    data:
      notification_id: "{{ 'android-answer-' ~ trigger.event.data.session_id }}"
      title: Android task answer
      message: >-
        Device: {{ trigger.event.data.device_id }}
        Session: {{ trigger.event.data.session_id }}
        Answer: {{ trigger.event.data.action_id }}
        Text: {{ trigger.event.data.response_text | default('(no text reply)') }}
```

The logical answer is `yes` or `no`, regardless of the visible button labels.
Match the event's `session_id` with the successful device's returned `session_id`
to identify a particular question. The notification ID above keeps answers from
different sessions distinct. A tag controls which phone notification is replaced. Use the session ID for correlation.

For free text, use the following sending action.

```yaml
action: android_device_control.ask_text
data:
  device_id: YOUR_DEVICE_ID
  title: Task reminder
  message: What should I remind you about?
  tag: task-choice
  reply_label: Reply
  require_unlock: true
response_variable: prompt_result
```

The same receiver gets `action_id: reply` and `response_text`. By default the notification closes after one reply. Add `allow_multiple_replies: true` to receive successive replies until the tag is cleared, replaced or the session expires. Duplicate text is treated as a new submission. Regular prompt mappings survive a restart and expire after 24 hours.

## Escalate to another person

To share the same alert, choose backup people or phones directly on the action. In this example the primary phone gets two attempts. If nobody acknowledges, the backup joins at minute 10 for the remaining two attempts. An acknowledgement from either phone ends both schedules. Snooze only changes the next reminder on the phone that was tapped. With several primary phones, the first one to reach the threshold starts the backup once.

```yaml
action: android_device_control.notify_until_acknowledged
data:
  device_id: YOUR_DEVICE_ID
  title: Freezer door
  message: Please check the freezer door.
  repeat_interval: "00:05:00"
  max_attempts: 4
  expires_after: "01:00:00"
  snooze_duration: "00:10:00"
  backup_person: person.alex
  backup_after: 2
  escalation_channel: Freezer alarm
  resume_after_restart: true
response_variable: freezer_alert
```

In this example each queued push expires by the next repeat. The final notification can wait up to one hour in cloud push if the device is offline. The alert still expires on schedule. A retained button works for up to 24 hours from the first send.

The integration selects backup registrations at the start. The primary `home_only` filter does not restrict backups. When no primary qualifies or every primary dispatch fails, backups start immediately and retry failed sends within the schedule. Review the selected people before sharing private messages. Use `backup_device_id` for specific phones, or combine it with `backup_person`. Duplicate targets are skipped. The response includes `backup_device_ids` when backups are selected. Check `backup_errors` for any unavailable recipients. A missing backup leaves the primary running. Later dispatch failures are logged.

A new incident using the same explicit tag and original recipient selection can replace a retained backup. An immediate fallback can also replace a backup still ringing for that selection. Unrelated alerts and questions retain ownership. If a primary send fails, check `freezer_alert.devices` for `dispatched: false` and `retry_scheduled: true`. The failed phone gets another chance on the next scheduled attempt, even if a different primary received the first send. A partial failure does not bring the backup forward. In this example, one acknowledgement ends retries on all phones. Use a unique tag for independent incidents.

After a successful primary dispatch, the default is to add backups on the last attempt. A custom threshold must leave at least one attempt. Speech remains limited to the primary phones. With resumption enabled, Home Assistant stores the alert content, timing and backup registrations to resume after a restart. To cancel the entire alert in a later step of the same script, pass `group_id: "{{ freezer_alert.group_id }}"` to `stop_notify_until_acknowledged`.

### Send a separate message on expiry

Use this approach when a backup should get different text after the full schedule. Avoid enabling both methods for the same alert unless you intend to send both messages.

This example uses one primary device. After the first attempt, the phone gets one final repeat on the chosen escalation channel. After one more interval without a response, the automation below sends a separate urgent message to a backup person. Android controls how the channel sounds.

```yaml
action: android_device_control.notify_until_acknowledged
data:
  device_id: YOUR_DEVICE_ID
  title: Freezer
  message: The freezer door is open.
  tag: freezer-door
  repeat_interval: 120
  max_attempts: 2
  escalation_channel: Household alerts
  resume_after_restart: true
```

```yaml
alias: Escalate the unanswered freezer alert
mode: queued
triggers:
  - trigger: android_device_control.notification_expired
    options:
      device_id: YOUR_DEVICE_ID
      tag: freezer-door
actions:
  - action: android_device_control.notify_urgent
    data:
      person_entity_id: person.alex
      channel: Household alerts
      title: Freezer
      message: The freezer alert went unanswered. Please check the door.
```

The [importable blueprint](../blueprints/automation/escalate_android_alert.yaml) provides the same pattern with selectors. Open **Settings → Automations & scenes → Blueprints → Import blueprint** and paste the GitHub URL for the YAML file. For a local installation, copy the file under `config/blueprints/automation/android_device_control/` and reload automations.

The backup action uses its own text to avoid passing the original alert content through the event bus. It has no repeat schedule and cannot trigger this expiry automation again. For groups, select one primary device to prevent duplicate escalations. Set `first_response_wins: true` on the original alert to clear the group after an acknowledgement. Expiry is per device. A late acknowledgement cannot recall a backup message already sent.

## Send a countdown to a room

```yaml
action: android_device_control.notify
data:
  area_id: kitchen
  title: Laundry
  message: Washing finishes in ten minutes.
  tag: laundry-timer
  countdown: "00:10:00"
  group: chores
  icon: mdi:washing-machine
  color: "#2196F3"
  click_action: /lovelace/laundry
  data:
    visibility: private
```

Area targeting uses the devices’ assigned Home Assistant area. The countdown changes how Android displays the notification. It does not create an Android alarm.

## Check receipt separately

```yaml
action: android_device_control.test_phone
data:
  device_id: YOUR_DEVICE_ID
  timeout: 20
response_variable: receipt
```

Check `receipt.devices[0].received` and `receipt.devices[0].latency_ms`. A timeout means no matching receipt arrived before the deadline. For ordinary notifications set `confirm_delivery: true` and listen for `android_device_control_notification_received` or the editor trigger `android_device_control.notification_received`. The receipt only confirms that Companion reported receiving the message.

`dispatched: true` only means that Home Assistant's notify action returned. Some
transport errors are logged internally by Mobile App instead of being raised.
