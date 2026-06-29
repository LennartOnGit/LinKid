# Kiosk Setup Guide

This is the end-to-end recipe for turning an iPhone SE into a child-facing LinKid kiosk: erase, supervise, install the PWA, lock it down. You'll need:

- An iPhone SE (2nd or 3rd gen ideal; 1st gen works with minor step adjustments)
- A Mac with [Apple Configurator](https://apps.apple.com/app/apple-configurator-2/id1037126344) installed
- A USB-to-Lightning cable
- The LinKid server already deployed (see the [README](../README.md))
- About 30 minutes

The setup splits into three stages: **supervise the device**, **install the LinKid Web Clip + restrictions**, then **lock the device into kiosk mode**. The third stage forks into two paths — pick one based on your priorities.

---

## Stage 1: Supervise the device

Supervision is a one-time iOS state that grants Apple Configurator administrative control. It requires a full erase.

1. Plug the iPhone SE into the Mac via Lightning cable. Trust the computer when prompted.
2. Open Apple Configurator → the device appears in the main pane.
3. Select the device → **Actions → Prepare**.
4. In the wizard:
   - **Configuration**: Manual.
   - **Server**: "Do not enroll in MDM" (unless you have an MDM; Configurator-only setups skip this).
   - **Supervise devices**: ✅ **check this**. This is the load-bearing checkbox.
   - **Organization**: pick whichever organization profile you set up in Configurator's preferences (or create one — name + email is enough).
   - **iOS setup**: skip setup assistant steps to minimize boot-time prompts (skip Siri, Touch ID, Passcode, Apple ID, etc).
5. Confirm — the device factory-resets. Wait for it to finish provisioning (~3 minutes).
6. After reboot, complete the iOS setup assistant manually for anything Configurator skipped (e.g., Wi-Fi). **Do not set a passcode** — kiosks should wake without authentication so the kid can answer calls.
7. Back in Configurator, the device's detail pane should now say **Supervised: Yes**. If not, the supervise checkbox didn't take — retry the wizard.

The device is now ready to receive configuration profiles. Don't add the kiosk profile yet — install the PWA first.

---

## Stage 2: Install the LinKid PWA

The PWA is installed by visiting the kiosk URL in Safari and adding to the Home Screen. This must be done **before** any lock profile, because Single App Mode (Path B) needs a Web Clip to lock to.

1. On the iPhone, open Safari. Navigate to `https://<your-linkid-host>/call?role=kiosk&dt=<KIOSK_DEVICE_TOKEN>` (mint the per-device token with `bin/linkid-admin mkdevice kiosk`).
2. Wait for the PWA to load. You should see the kiosk UI with the violet accent.
3. Tap **Share → Add to Home Screen**. iOS pre-fills the label as "LinKid" from the manifest.
4. Tap **Add**. The icon appears on the Home Screen.
5. Open the LinKid Web Clip from the Home Screen. The PWA should launch in standalone mode (no Safari chrome).
6. **Tap the 🔔 bell** in the top-right corner. Allow notifications when iOS prompts. The bell disappears once the push subscription is registered against the server.
7. Place a test call from the parent device to confirm the PWA receives the incoming call envelope and rings.

If anything is off here — manifest doesn't load, bell doesn't appear, push subscription isn't registered — fix it before proceeding. The lockdown stage prevents access to Safari, so debugging gets much harder afterward.

---

## Stage 3: Pick a lockdown path

This is the consequential decision. iOS has a hard constraint: **App Lock (Single App Mode) suppresses Web Push notifications from the locked app** (Apple radar #35539728, "behaves correctly"). You can have one or the other, not both:

- **Path A — Restrictions only**: no Single App Mode. The Home Screen exists but is locked to one icon. Notifications fire normally. Cost: one extra tap from the lock screen to re-enter the app.
- **Path B — Single App Mode**: the device is permanently locked to the LinKid Web Clip. No Home Screen visible. Cost: notifications are suppressed when the device is locked/asleep. The kid only hears the in-app ring when actively using the device.

If the parent calls primarily while the kid is using the kiosk (e.g., scheduled video calls), **Path B** is fine. If the parent needs to spontaneously summon the kid from another room while the device is asleep, **Path A** is the only one that works.

You can change your mind later — both paths are reversible from Configurator, though switching away from Path A requires erasing the device (see [Exiting / switching paths](#exiting--switching-paths)).

### Path A — Restrictions only (notifications work)

1. Drag `profiles/path-a-restrictions.mobileconfig` from this repository onto the tethered iPhone's tile in Configurator (or right-click the device → Add → Profiles → pick the file).
2. The profile installs in one shot. It contains:
   - The LinKid Web Clip (replaces the Safari-installed one with a managed one tied to this profile).
   - Restrictions limiting visible apps to just the LinKid Web Clip and Settings (the latter so a parent can reach Settings; remove from `whitelistedAppBundleIDs` if you don't want even that).
   - Wi-Fi credentials so the device auto-rejoins on cold boot.
3. The Home Screen now shows only the LinKid icon. Tapping it launches the app. Pressing the Home button returns to the Home Screen.
4. Re-tap the 🔔 bell in the PWA — the managed Web Clip has a fresh identity, so push permission needs to be re-granted.
5. Place a test call. The notification should arrive even when the device is asleep.

### Path B — Single App Mode (auto-launch, no background notifications)

Path B is **two profiles**, installed in order: first the Web Clip + restrictions + Wi-Fi (`path-b-base.mobileconfig`), then App Lock + Notification Settings (`path-b-applock.mobileconfig`). The split matters: iOS installs all payloads in a single profile in parallel, and if App Lock activates against `com.apple.webapp` before the Web Clip registers that bundle, the locked app has no URL → **black screen**. Sequencing as two profiles guarantees the Web Clip exists when App Lock fires.

1. Generate both profiles: `scripts/gen-profile.sh b` produces `profiles/path-b-base.local.mobileconfig` and `profiles/path-b-applock.local.mobileconfig`.
2. Drag `path-b-base.local.mobileconfig` onto the device first. It installs:
   - The managed LinKid Web Clip.
   - The restrictions (without `whitelistedAppBundleIDs` since App Lock makes the Home Screen invisible anyway).
   - Wi-Fi credentials.
   Wait ~5 seconds for the LinKid Web Clip to appear on the Home Screen.
3. Drag `path-b-applock.local.mobileconfig` onto the device. It installs:
   - **App Lock** payload locking the device to `com.apple.webapp` (the Web Clip's bundle ID).
   - **Notification Settings** payload granting Critical Alerts capability (does not bypass App Lock suppression, but documented for completeness).
4. The device immediately enters Single App Mode. The Home button is now a no-op (or rather, a "wake the screen" button). The kiosk is sealed.
5. Re-tap the 🔔 bell. Push subscription registers, but be aware that notifications won't fire while the device is locked-and-asleep — only when the PWA is foregrounded with the screen on.
6. The in-app `KioskAlerts` ring still works for incoming calls *while the kid is actively using the device*.

### Exiting / switching paths

Tether the iPhone back to the Mac, open Configurator:

- **To exit lockdown entirely**: Profiles tab → select the LinKid profile → Remove. The device returns to a normal supervised state. **Path A exception:** the Path A profile sets `PayloadRemovalDisallowed=true`, so the child can't delete it on-device via the whitelisted Settings app — which also means it can't be removed from the Profiles tab. To remove or switch away from Path A you must **Erase All Content and Settings** (Configurator → Erase) and re-supervise.
- **To switch from Path A to Path B**: because Path A is now non-removable on-device (see above), Erase All Content and Settings (Configurator → Erase) and re-supervise, then install the Path B profile. Re-tap the 🔔 bell once the new managed Web Clip is in place.
- **To exit Single App Mode without removing the profile (Path B)**: Actions → Advanced → Stop Single App Mode. The Web Clip stays installed, the restrictions stay applied, but the device behaves normally. Useful for parent admin access.

---

## Troubleshooting

### Notifications stop working after install
Most likely cause: the push subscription is bound to an old Web Clip identity from a previous install. Every "delete + reinstall" of the Web Clip orphans the prior subscription on the server. Fix:

```bash
docker exec linkid-app python3 -c "
import sqlite3
c = sqlite3.connect('/data/linkid.sqlite')
c.execute('DELETE FROM push_subscription WHERE role = ?', ('kiosk',))
c.commit()
"
```

Then on the iPhone, open the PWA and re-tap the 🔔 bell.

### Profile install fails with "payload is invalid"
- Verify supervision: Configurator's device detail pane must show **Supervised: Yes**. If not, re-do the Prepare wizard.
- Check Apple Configurator version: 2.18 or later (earlier versions mishandle Web Clip payloads).
- The profile's `PayloadIdentifier` must be ASCII-only (no emoji, no leading/trailing whitespace). The shipped profiles are correct; this only matters if you edited them.

### Cold boot shows a white screen instead of the PWA
This is the Wi-Fi race: Single App Mode launches the Web Clip before Wi-Fi negotiates. The service worker has an offline fallback that handles this — once the SW has been registered on at least one successful launch, future cold boots show a "Connecting…" splash that polls and reloads when Wi-Fi comes up. If you're stuck on a true white screen on a freshly installed kiosk, the SW hasn't been cached yet — force-restart the device:

- **SE 2nd / 3rd gen**: press and quickly release Volume Up, then Volume Down, then hold the Side button until the Apple logo appears.
- **SE 1st gen**: hold Home + Sleep/Wake together until the Apple logo appears.

Once back online, the SW will cache the splash and future cold boots will be self-healing.

### Camera or microphone prompts every session
iOS Safari treats per-site permissions as "Ask" by default. To make them persistent for the LinKid kiosk (the only site reachable):

1. Reach iPhone Settings. **Path A:** open the whitelisted Settings app directly — no profile change needed (Settings is allowed by `whitelistedAppBundleIDs`, and the profile is non-removable anyway). **Path B:** temporarily Stop Single App Mode (Configurator → Actions → Advanced → Stop Single App Mode) so Settings is reachable.
2. iPhone Settings → Safari → Settings for Websites → **Camera → Allow**, **Microphone → Allow**.
3. **Path B:** re-engage Single App Mode (Configurator → Actions → Start Single App Mode). **Path A:** nothing to undo.

The setting persists across cold boots and re-locks.

### Configuration Profile UUID collisions
If a profile fails to install with an error about an existing profile, you've likely already installed an earlier version with the same `PayloadUUID`. The shipped profiles use fixed UUIDs at the top level so that reinstalls update in place. If you've edited a profile and bumped the UUID, remove the old profile first via Configurator's Profiles tab.

---

## What's in each profile

Path A is one file. Path B is two files — App Lock is split out so iOS can finish installing the Web Clip before Single App Mode locks to `com.apple.webapp` (otherwise: black screen).

| Payload | `path-a-restrictions` | `path-b-base` | `path-b-applock` |
|---|---|---|---|
| Managed Web Clip (`com.apple.webClip.managed`) | ✅ | ✅ | — |
| Restrictions (`com.apple.applicationaccess`) | ✅ — includes `whitelistedAppBundleIDs` | ✅ — no app allowlist | — |
| Wi-Fi (`com.apple.wifi.managed`) | ✅ | ✅ | — |
| App Lock (`com.apple.app.lock`) | — | — | ✅ — locks to `com.apple.webapp` |
| Notification Settings (`com.apple.notificationsettings`) | — | — | ✅ — grants Critical Alerts (informational only) |

The profiles are designed to be edited before deploying:

- **Wi-Fi SSID + password**: must be updated to match your home network before installing. Look for `SSID_STR` and `Password` in the XML.
- **Server URL + token**: the Web Clip's `URL` field must be updated to match your deployment (`https://your-host/call?role=kiosk&dt=…`).
- **Icon**: the `Icon` field is a base64 PNG; replace with your own if you've branded differently than the LinKid default.

After editing, `plutil -lint <file>.mobileconfig` will confirm the XML is still valid before you try to install.
