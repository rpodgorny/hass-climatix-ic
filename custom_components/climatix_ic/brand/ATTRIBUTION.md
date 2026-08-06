# Brand assets — attribution and licence

## The artwork

| File | Size | Contents |
|---|---|---|
| `icon.svg` | 512×512 | white thermometer glyph on a teal (`#009999`) rounded square |
| `icon.png` | 256×256 | raster export of `icon.svg` |
| `icon@2x.png` | 512×512 | same, 2× |

The composition (teal rounded square, glyph placement and scale) is original
work for this repository. The **thermometer glyph itself is the `thermometer`
icon from [Material Design Icons](https://pictogrammers.com/library/mdi/)**
(Pictogrammers), recoloured white and scaled; the path data is unmodified.

Material Design Icons are licensed under the
[Apache License 2.0](https://github.com/Templarian/MaterialDesign/blob/master/LICENSE),
which permits redistribution and modification. That licence, not this
repository's GPL-3.0, governs the glyph.

## Why it is here

Home Assistant identifies each integration by an icon for the device or service
it talks to — that is the purpose of the
[home-assistant/brands](https://github.com/home-assistant/brands) repository,
and since Home Assistant 2026.3 a custom integration may ship the same assets
locally and have them served through HA's brands proxy.

## Trademarks

This icon contains **no Siemens logo, wordmark or other Siemens artwork** — a
generic thermometer was used deliberately instead. "Siemens" and "Climatix" are
trademarks of Siemens AG and are used in this project only **descriptively**,
to identify the system this integration talks to. This project is **not
affiliated with, endorsed, sponsored by or supported by Siemens**.
