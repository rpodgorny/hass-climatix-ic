# Climatix IC — Home Assistant integration

[![HACS: custom](https://img.shields.io/badge/HACS-custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories)
[![Validate](https://github.com/rpodgorny/hass-climatix-ic/actions/workflows/validate.yml/badge.svg)](https://github.com/rpodgorny/hass-climatix-ic/actions/workflows/validate.yml)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

Pulls temperatures, pump states and other datapoints from a Siemens **Climatix IC**
heating plant into Home Assistant. No cloud broker, no Docker, no YAML — add it from
the UI, enter your account, and the plant's datapoints show up as entities.

It logs in to the Climatix IC cloud the same way the web UI does (Azure AD B2C +
authenticator TOTP), discovers every datapoint the plant knows — the overview page
and the full device tree — groups them under their controllers, and polls their
values. Datapoints the plant has no reading for are created pre-disabled; re-enable
any of them from the entity UI when it gains a value. Entity names, units and types
come straight from Climatix.

## Installation

### HACS (custom repository)

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rpodgorny&repository=hass-climatix-ic&category=integration)

Or manually:

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/rpodgorny/hass-climatix-ic`, category **Integration**.
2. Install **Climatix IC**, then restart Home Assistant.
3. **Settings → Devices & Services → Add Integration → Climatix IC.**

### Icon

The integration ships its own artwork in `custom_components/climatix_ic/brand/`
(`icon.png` 256×256, `icon@2x.png` 512×512). The thermometer glyph is from
[Material Design Icons](https://pictogrammers.com/library/mdi/) (Apache-2.0),
deliberately generic — no Siemens logo; see
[`brand/ATTRIBUTION.md`](custom_components/climatix_ic/brand/ATTRIBUTION.md).
Since [Home Assistant 2026.3](https://developers.home-assistant.io/blog/2026/02/24/brands-proxy-api/)
these are served straight from the integration through HA's brands proxy — no
submission to [home-assistant/brands](https://github.com/home-assistant/brands)
and no manifest entry required. On older Home Assistant the UI falls back to a
default icon.

### Manual

Copy `custom_components/climatix_ic/` into your Home Assistant
`config/custom_components/` directory and restart.

## Configure

You need three things:

| Field | What it is |
|-------|-----------|
| **Email** | your Climatix IC login |
| **Password** | your Climatix IC password |
| **TOTP secret** | the **base32 secret** behind your authenticator app's QR code — *not* the 6-digit code |

If your account has more than one plant you'll be asked to pick one; a single plant is
selected automatically.

### Getting the TOTP secret

Climatix IC enforces two-factor authentication, so the integration needs the *secret*
that generates the 6-digit codes (it computes the codes itself). The secret is a base32
string — letters `A–Z` and digits `2–7`, e.g. `JBSWY3DPEHPK3PXP`. Case, spaces, dashes and
trailing `=` padding don't matter — paste it exactly as it's shown; Climatix's MFA screen
shows it in lowercase.

**Easiest — grab it when you set 2FA up.** On the "scan this QR code" screen there's
almost always a *"can't scan?"* / *"enter setup key manually"* link. The key it shows
**is** the base32 secret. Copy it. Done.

**Already set up? Convert the QR.** You need the QR's underlying text, then convert it:

1. Get the QR text:
   - *Setup QR* — if you still have the original 2FA setup QR, scan it with any QR-reader
     app. The text looks like `otpauth://totp/...?secret=XXXX&issuer=...`.
   - *Already only on your phone* — in **Google Authenticator** choose **Transfer
     accounts → Export**, pick the Climatix account, and scan the QR it shows with a QR
     reader. The text looks like `otpauth-migration://offline?data=...`.
2. Convert it with the bundled helper (Python 3, standard library only, fully offline):

   ```
   python3 tools/totp_secret.py 'otpauth://totp/...?secret=...'
   python3 tools/totp_secret.py 'otpauth-migration://offline?data=...'
   ```

   It prints `account: SECRET`. Use `SECRET` in the integration's **TOTP secret** field.

   - `otpauth://` already contains a base32 secret — the tool just extracts it.
   - `otpauth-migration://` (the Google Authenticator export) stores the secret as raw
     bytes; the tool base32-encodes it for you.

Store the secret somewhere safe; Home Assistant keeps it encrypted in the config entry.
Don't paste it into untrusted websites — it's the full second factor.

## Reconfigure

**Reconfigure**, in the integration entry's ⋮ menu, reads the whole plant again with
the saved credentials. It takes a few minutes and shows its progress. Run it when:

- **You upgraded from a version before 0.4.** Those versions kept no list of the
  plant's datapoints, so the entry fails to load and says so until you reconfigure
  it. Your existing entities, their ids and their history are kept.
- **The plant changed** — a controller was added, or datapoints appeared — and you
  want entities for the new datapoints. Restarting Home Assistant never adds entities;
  only Reconfigure does.

Reconfigure only adds entities; it never removes one. An entity whose datapoint is
gone from the plant, or now belongs to another entity type, stays in Home Assistant
with its history and is shown as no longer provided by the integration. The Home
Assistant log lists these entities after a reconfigure; delete the ones you don't
need by hand.

## Options

**Configure** on the integration lets you change the **poll interval** (default 120 s).

## Notes & limitations

- **Read-only for now.** Sensors and binary sensors only — it does not write setpoints
  or modes. This is **not a technical dead end**: many datapoints are writable in
  Climatix, and a write path (`number` / `select` / `switch` entities) is a natural next
  step. It simply hasn't been built yet because the account used to develop this
  integration is a `LimitedUser` whose plant privileges are only
  `AppsDashboardManage`, `PlantAlarm`, `WebAccess` — **no datapoint-write privilege at
  all**, so there was no way to test writing without shipping blind, untested code.
  If you have an account with operate/command privilege on the plant (or an APIM
  subscription key for the documented `PUT /DataPoints` API), open an issue — write
  support can be added and validated properly.
- **Cloud polling.** The overview page is re-read every poll; the rest of the device
  tree in small rotating slices, so a full tree refresh takes many intervals — roughly
  an hour at the default. The Climatix server reads one datapoint per request and is
  slow by design; keep the interval reasonable. The session is reused and only
  re-established when it expires.
- Datapoint captions from Climatix are not unique (e.g. two boilers both report
  *"Boiler temp actual value"*); repeats are separated by their menu path or the
  tree's own slot text, with the datapoint id as the last resort.

## Disclaimer

Unofficial, not affiliated with Siemens. Uses the same private cloud endpoints as the
Climatix IC web app, which may change without notice.

## License

[GNU GPL v3](LICENSE) — you may use, modify and redistribute it, but distributed
modifications must also be released under the GPL.
