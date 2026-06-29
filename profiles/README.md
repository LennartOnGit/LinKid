# LinKid Kiosk Profiles

Apple Configuration Profile templates for locking down a supervised iPhone as a LinKid kiosk. Pick a path that matches your priorities (notifications vs. auto-launch), populate the placeholders, then install via Apple Configurator.

## Which path

| Path | Files | Mode | Trade-off |
|---|---|---|---|
| **A** | `path-a-restrictions.mobileconfig` | Restrictions only — Home Screen exists but is locked to LinKid (+ Settings) via `whitelistedAppBundleIDs`. | **Notifications work** even when the device is locked + asleep. UX cost: kid taps the LinKid icon from the Home Screen after each wake. |
| **B** | `path-b-base.mobileconfig` + `path-b-applock.mobileconfig` | Single App Mode — device is locked to the LinKid Web Clip; Home button is a no-op. | **Auto-launches** into LinKid on every wake. iOS suppresses Web Push notifications from the locked app by design ([radar #35539728](https://feedbackassistant.apple.com/feedback/35539728)), so the kiosk only rings in-app when foregrounded. |

If background notifications matter — pick Path A. If the kiosk lives on a side table for scheduled use and you want the kid to never see anything but LinKid — pick Path B. The choice is reversible (remove the profile via Configurator and install the other).

### Why Path B is two profiles

iOS installs all payloads in a profile in parallel. If `com.apple.app.lock` and `com.apple.webClip.managed` are in the same profile, App Lock tries to lock the device to `com.apple.webapp` before the Web Clip has registered that bundle — the device boots into a locked Safari with no URL → **black screen**. Installing the Web Clip first (path-b-base), then App Lock (path-b-applock) guarantees the bundle exists before Single App Mode engages.

## Generating populated profiles

The easy path is the helper script:

```bash
scripts/gen-profile.sh            # prompts for path + Wi-Fi
scripts/gen-profile.sh a          # Path A directly
scripts/gen-profile.sh b          # Path B directly
```

It reads the hostname from `server/.env`, prompts for a **kiosk device token** (mint one with `bin/linkid-admin mkdevice kiosk "Kid iPad"`) and Wi-Fi credentials, substitutes the placeholders, and validates the output with `plutil`. The Web Clip URL uses a per-device `?dt=` token — so a lost/retired kiosk is revoked individually (`bin/linkid-admin revoke <id>`) without touching the others. Output files (all gitignored):

- Path A → `profiles/path-a-restrictions.local.mobileconfig`
- Path B → `profiles/path-b-base.local.mobileconfig` + `profiles/path-b-applock.local.mobileconfig`

### Manual alternative

Copy the template(s) to `*.local.mobileconfig` variants (gitignored) and edit there. **Never edit the committed templates in-place.**

```bash
cp profiles/path-b-base.mobileconfig    profiles/path-b-base.local.mobileconfig
cp profiles/path-b-applock.mobileconfig profiles/path-b-applock.local.mobileconfig  # no placeholders, just copy
$EDITOR profiles/path-b-base.local.mobileconfig
```

Inside the XML, the placeholders are entity-encoded — search for `&lt;YOUR_LINKID_HOST&gt;` (not `<YOUR_LINKID_HOST>`):

| Placeholder | Replace with | Lives in |
|---|---|---|
| `<YOUR_LINKID_HOST>` | The hostname where your LinKid server is reachable (e.g. `linkid.example.com`) | `path-a-*` and `path-b-base` Web Clip `URL` |
| `<YOUR_KIOSK_DEVICE_TOKEN>` | A per-device kiosk token from `bin/linkid-admin mkdevice kiosk` (goes in the URL as `?dt=`). | same |
| `<YOUR_WIFI_SSID>` | Your kiosk's Wi-Fi network name | same — `SSID_STR` |
| `<YOUR_WIFI_PASSWORD>` | Your kiosk's Wi-Fi password | same — `Password` |

`path-b-applock.mobileconfig` has no placeholders (just App Lock + Notification Settings).

Optional tweaks:
- Wi-Fi `EncryptionType` (default `WPA2`; change to `WPA3`, `Any`, or `None` if applicable).
- Web Clip `Icon` (a base64-encoded PNG). Replace with your own 180×180 PNG via `base64 -i your-icon.png` if you've rebranded.
- Restrictions: the shipped defaults are a fairly aggressive lockdown — review and relax anything you don't need.

Validate before installing:

```bash
plutil -lint profiles/path-b-base.local.mobileconfig
plutil -lint profiles/path-b-applock.local.mobileconfig
```

If you accidentally edit a committed template in-place, run `git diff profiles/` and confirm no real values show up before committing. See [`../SECURITY.md`](../SECURITY.md) for the full secret-handling policy.

## Install order

### Path A

1. Tether the supervised iPhone to your Mac.
2. Open Apple Configurator → confirm **Supervised: Yes**.
3. Drag `path-a-restrictions.local.mobileconfig` onto the device tile.
4. Open LinKid from the Home Screen, tap the 🔔 bell to subscribe to push.

### Path B (two profiles, **install order matters**)

1. Tether the supervised iPhone to your Mac.
2. Open Apple Configurator → confirm **Supervised: Yes**.
3. Drag `path-b-base.local.mobileconfig` onto the device. Wait ~5 seconds; the LinKid Web Clip should appear on the Home Screen.
4. Drag `path-b-applock.local.mobileconfig` onto the device. Single App Mode engages and the device boots straight into LinKid.
5. Tap the 🔔 bell (in-app) to subscribe to push (limited under App Lock — see the note below).

If you install them at once or in reverse order, iOS may activate App Lock against an unregistered bundle and you'll see a black screen. To recover: remove both profiles, then reinstall in order.

## Removing or switching paths

- **Remove via Configurator**: Profiles tab → select the LinKid profile(s) → Remove. The device returns to a regular supervised state. **Path A exception:** the Path A profile sets `PayloadRemovalDisallowed=true` so the child cannot delete it on-device via the whitelisted Settings app — which also means it can't be removed from the Profiles tab. To remove or switch away from Path A you must **Erase All Content and Settings** (Configurator → Erase) and re-supervise.
- **Switch from A to B**: because Path A is now non-removable on-device (see above), erase the device (Configurator → Erase) and re-supervise, then install path-b-base, then path-b-applock. Re-tap the 🔔 bell.
- **Switch from B to A**: remove both Path B profiles, install path-a-restrictions. Re-tap the 🔔 bell.
- **Pause Single App Mode without uninstalling (Path B)**: Actions → Advanced → Stop Single App Mode. The Web Clip + restrictions stay applied; Single App Mode toggles off. Re-engage via Actions → Start Single App Mode.

## Payload reference

Each profile is a standard Apple Configuration Profile. Inspect with `plutil -extract PayloadContent xml1 -o - <file>`.

| Payload type | path-a-restrictions | path-b-base | path-b-applock | Purpose |
|---|---|---|---|---|
| `com.apple.webClip.managed` | ✅ | ✅ | — | Installs LinKid as a managed Web Clip (vs. a Safari-installed one) so it has a stable bundle identity (`com.apple.webapp`). |
| `com.apple.applicationaccess` | ✅ (with allowlist) | ✅ (no allowlist) | — | Restrictions — locks down iCloud sync, app store, Siri, lock-screen widgets, etc. Path A also restricts the Home Screen to only LinKid + Settings via `whitelistedAppBundleIDs`. |
| `com.apple.wifi.managed` | ✅ | ✅ | — | Pre-loaded Wi-Fi credentials so the device auto-rejoins on cold boot. |
| `com.apple.app.lock` | — | — | ✅ | Single App Mode targeting `com.apple.webapp`. |
| `com.apple.notificationsettings` | — | — | ✅ | Forces notification config for the Web Clip (informational under App Lock — see note below). |

### About the Notification Settings payload in Path B

The Notification Settings payload grants `CriticalAlertEnabled` on the Web Clip's bundle identifier. In theory, Critical Alerts bypass Focus Mode, the silent switch, and App Lock's notification suppression. In practice, Apple does not allow iOS Web Push to issue Critical Alerts — that capability is reserved for native apps with the entitlement. The payload is kept in the file for completeness and so the device is fully prepared *if* Apple ever opens Critical Alerts to Web Push, but at time of writing it does not unlock background notifications under Single App Mode. Use Path A if background notifications are required.
