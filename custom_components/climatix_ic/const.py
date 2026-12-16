"""Constants for the Climatix IC integration."""

from __future__ import annotations

import logging
from collections.abc import Iterable

DOMAIN = "climatix_ic"
LOGGER = logging.getLogger(__package__)

MANUFACTURER = "Siemens"

CONF_TOTP_SECRET = "totp_secret"
CONF_PLANT_ID = "plant_id"
CONF_SCAN_INTERVAL = "scan_interval"

DEFAULT_SCAN_INTERVAL = 120  # seconds; a poll re-reads every enabled datapoint
MIN_SCAN_INTERVAL = 30


def datapoint_uid(entry_id: str, pid: int | str) -> str:
    """The HA unique_id for one datapoint.

    Single source of truth for the format: entity.py uses it when it creates the
    entity, and the coordinator uses it to map a registry entry back to the
    datapoint it belongs to. Keep both sides in sync through this.
    """
    return f"{entry_id}_{pid}"


def active_descriptors(
    descriptors: list[dict], entry_id: str, registry_entries: Iterable
) -> list[dict]:
    """The descriptors whose entity is not disabled.

    `registry_entries` is any iterable of entity-registry entries exposing
    `.unique_id`, `.config_entry_id` and `.disabled_by`. A datapoint is skipped
    only when its own entity — matched by unique_id and scoped to this config
    entry — is disabled. `disabled_by` is truthy for user, integration, device,
    area and config-entry disabling alike, so anything disabled is skipped
    regardless of who disabled it; HA would not load such an entity anyway, so
    polling it would be pure waste.
    """
    disabled = {
        r.unique_id
        for r in registry_entries
        if r.config_entry_id == entry_id and r.disabled_by
    }
    if not disabled:
        return descriptors
    return [d for d in descriptors if datapoint_uid(entry_id, d["pid"]) not in disabled]
