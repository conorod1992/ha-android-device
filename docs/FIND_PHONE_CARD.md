# Find phone card

Use a single card on a shared dashboard to choose one of several Android phones or tablets. Each card has its own list, nicknames and sound settings. Each browser makes its own selection. The search itself is shared across dashboards and automations.

<img src="images/find-phone.png" alt="Find phone in light mode" width="340"> <img src="images/find-phone-dark.png" alt="Find phone in dark mode" width="340">

## Add the card

1. [Install Android Device Control](../README.md#installation) as an **integration** through Marketplace (HA 2026.11 and newer) or standalone HACS (older supported versions), restart Home Assistant and add the integration under **Settings → Devices & services**. Existing users can keep their entry.
2. Reload the dashboard in your browser or reopen the Companion App. The integration serves the card from its own directory and registers it with Home Assistant. No separate dashboard package, resource entry or file under `www` is required.
3. Edit your dashboard. Choose **Add card → By card** and search for **Find phone**. If your version opens the card list directly, just search there.
4. Tick the devices to include. The editor checks Mobile App registrations and skips iOS and identifiable Wear OS devices. Give phones with similar names distinct nicknames. These apply only to this card.
5. Set the title and options, then select **Save** and **Done**. The card works independently of the optional button, ringer and media volume entities.

![Selecting two phones, setting nicknames and configuring flashlight and speech in the dashboard editor](images/find-phone-editor.png)

The card list is a display preference. It does not change Home Assistant permissions. Only put devices on a shared dashboard if its users should be able to ring them.

## Use the controls

Select a phone and tap **Ring**. In speech mode the button says **Speak**. Select the same phone and tap **Stop** to end its search. Selecting a different phone leaves other searches running. **Stop** is available even without a current session so you can request cleanup after a restart.

- **Ringing requested** means Home Assistant has an active Find Phone session. The indicator also follows searches started by other users, scripts or automations. It resets after Stop, a supported unlock event, the last repeat interval or integration unload. It cannot verify that the phone made a sound.
- **Use flashlight** requests the flashlight at the start and asks the phone to switch it off when the session ends normally. This can switch off an already-lit flashlight. Shutdown or loss of connectivity can prevent cleanup.
- **Speak instead of ringing** uses Companion text to speech on the maximum alarm stream. The default phrase is “Finding phone”. Avoid private information in the message.
- **Show battery and last update** uses available Mobile App entities visible to the dashboard user. Battery needs a percentage sensor. **Updated** is the most recent state update from that device’s sensors, binary sensors or trackers. It is an estimate of last activity, not an online check. Missing details are omitted. Turn this option off for a simpler card.

The existing [Find Phone action](../README.md#find-phone) controls repeat limits, sound and stop behavior. The card uses its default timing.

## YAML example

The visual editor creates this configuration for you. If writing YAML, replace the example keys with the device registry IDs from each Mobile App device page URL. Use the same ID in both places when giving a phone a nickname.

```yaml
type: custom:android-device-control-find-phone
title: Family phones
devices:
  - pixel_device_id
  - galaxy_device_id
nicknames:
  pixel_device_id: Alex’s Pixel
  galaxy_device_id: Sam’s Galaxy
flashlight: false
speech: true
message: "I'm over here!"
show_details: true
```

Only `type` and `devices` are needed. The title defaults to **Find phone**, ringing is the default sound and the flashlight is off by default. Details are shown when available.

## Updating

HACS and manual installations use the same bundled card. After updating, restart Home Assistant and refresh the browser or reopen Companion. The integration advertises a module URL that includes its installed version, so a new version requests the new card. No dashboard resource entry is required. Existing cards keep their settings.

## Troubleshooting

- If the card is missing, verify that the integration is loaded, refresh the frontend and search **By card**. For a manual installation, copy the complete integration folder including `find-phone-card.js`.
- If a phone is missing or unavailable, check its Mobile App registration and run **Android Device Control → Check device compatibility**. A replacement registration may need to be selected again.
- If the indicator shows **Status unavailable**, refresh the dashboard and check the Home Assistant connection. You can still request Stop.
- A disconnected phone can miss a request. Check notification permissions, the Find Phone channel and Android power settings. The card does not provide location tracking.
