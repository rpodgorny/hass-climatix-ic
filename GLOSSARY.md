# Climatix IC

A Home Assistant integration for Climatix IC heating plants. It signs in headlessly
(Azure B2C plus TOTP), discovers the plant's datapoints and exposes them as entities.

## Language

**TOTP secret**:
The base32 string that identifies the second factor behind a Climatix IC login. Its
display form may vary — casing, grouping, padding — that is formatting, not value;
the value itself is fixed.
_Avoid_: setup key (authenticator-app jargon); TOTP code (the 6-digit output — a
different thing, never entered into the integration).