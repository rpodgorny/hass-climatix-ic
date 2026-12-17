"""Diagnostics for Climatix IC."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from . import ClimatixConfigEntry
from .const import CONF_DESCRIPTORS, CONF_PLANT_ID, CONF_TOTP_SECRET

# The TOTP secret is the full second factor and the plant id identifies the
# installation, so both are redacted alongside the credentials. `title` is the
# plant name. Datapoint captions (descriptor "name") and values are deliberately
# NOT redacted — they are what a bug report is about.
TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_TOTP_SECRET,
    CONF_PLANT_ID,
    "title",
    "unique_id",
    "plantId",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ClimatixConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    # The persisted catalog travels inside entry.data, but the top-level
    # "descriptors" below already dumps it — drop the nested copy so a bug
    # report does not carry the same ~40–50 KB twice.
    entry_dict = entry.as_dict()
    data = dict(entry_dict.get("data") or {})
    data.pop(CONF_DESCRIPTORS, None)
    entry_dict["data"] = data
    return {
        "entry": async_redact_data(entry_dict, TO_REDACT),
        "descriptors": async_redact_data(
            {"items": coordinator.descriptors or []}, TO_REDACT
        )["items"],
        # keys are datapoint ids (ints); JSON needs string keys
        "values": {str(k): v for k, v in (coordinator.data or {}).items()},
    }
