# Companion end-to-end tests

The Android end-to-end workflow runs for pull requests and can be run manually.
The Release workflow also requires it to pass before publishing.

On Tuesdays the same job uses Android 16 (API 36) and the latest stable
Companion release. This also runs when the manual **latest** input is enabled.
It selects the minimal APK by name and verifies the SHA-256 digest published
with that release. Pull requests and releases run one pinned emulator only.

The pinned job boots an Android 15 (API 35) x86_64 emulator and installs the official **2026.10.1
minimal Companion APK**, verified against its published SHA-256 digest. A fresh official Home Assistant **2026.7.2** container loads this checkout's custom integration. The tests create
a disposable owner account, onboard Companion through its UI, and use its real
Mobile App registration and persistent WebSocket connection for local push.
No personal credentials, Firebase project, or externally reachable server is needed.
The emulator grants notification permission and unrestricted background access.
After registration, the app resumes and a real notification handshake verifies that
its local push worker is connected before the test cases begin.

The tests check the following behavior.

- Determinate and indeterminate progress, the alert-once flag and cleanup.
- Android 16 Live Update progress, ongoing and alert-once flags on the weekly run. Android determines whether to promote the notification.
- A notification button returning the correct device, session, and logical action.
- A typed reply returning the text and the one-shot notification closing after the reply.
- A receipt event originating from Companion and the timed `test_phone` action.
- Same-tag acknowledgement replacement and a real acknowledgement button stopping repeats.
- Snoozing a separate alert, verifying that it clears, then acknowledging its scheduled reminder. This shares the no-repeat check's observation window.
- Find Phone's Stop button clearing its notification and preventing later attempts.

Android's active notification records provide the rendering assertions. Action and
reply tests click System UI, then assert the resulting Home Assistant events. They
do not inject simulated broadcasts or call Companion's internal receiver directly.
The workflow uploads JUnit results, notification records, logcat, a final screenshot,
and UI hierarchy. The progress test also captures its notification shade.

The normal unit suite also checks harness failure paths: container cleanup after
diagnostic failures, occupied-port refusal, and WebSocket correlation and deadlines.

To reproduce locally on Linux, start a disposable emulator and run the following commands.

```sh
pip install pytest==8.4.1 pytest-asyncio==1.1.0 requests==2.32.5 uiautomator2==3.5.0 websocket-client==1.9.0
docker pull ghcr.io/home-assistant/home-assistant:2026.7.2
# Download and verify companion.apk using the workflow's pinned URL and digest.
python -m pytest e2e/android -v --junitxml=e2e-artifacts/results.xml
```

Docker must be available and port 8123 must be free. The emulator reaches its host through `10.0.2.2`. These tests
are separate from the normal `pytest` suite. APK upgrades should update both the URL
and digest and be validated through this workflow.

This covers local push on stock emulated Android. It does not measure Firebase
delivery, audible output, physical flashlight behavior, or manufacturer power policies.
