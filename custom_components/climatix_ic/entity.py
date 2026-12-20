"""Shared entity base for Climatix IC."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import async_generate_entity_id
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_PLANT_ID,
    DOMAIN,
    MANUFACTURER,
    controller_device_id,
    controller_device_name,
    datapoint_uid,
)
from .coordinator import ClimatixCoordinator


class ClimatixEntity(CoordinatorEntity[ClimatixCoordinator]):
    """Common wiring: one HA entity per Climatix datapoint."""

    # False: friendly name is the caption alone, not "<plant> <caption>" - a single hub is
    # the common case, so the plant prefix is just noise. entity_id stays namespaced (below).
    _attr_has_entity_name = False

    def __init__(
        self, coordinator: ClimatixCoordinator, entry: ConfigEntry, desc: dict, platform: str
    ) -> None:
        super().__init__(coordinator)
        self._pid = desc["pid"]
        self._attr_name = desc["name"]  # Climatix caption -> friendly name only
        self._attr_unique_id = datapoint_uid(entry.entry_id, desc["pid"])
        # Pre-disable: the entity of a datapoint the sweep found empty is born
        # disabled. Home Assistant applies this default only when it first
        # registers the entity, so an entity that already exists keeps the
        # state the user gave it (ADR 0004). A read error is not in the empty
        # set, so it never pre-disables.
        self._attr_entity_registry_enabled_default = desc["pid"] not in coordinator.empty
        # The entity_id must NOT start with the (arbitrary, mutable) plant name, or a plant
        # called e.g. "bthome" would collide with another integration. Namespace it with our
        # domain, a short plant discriminator (plants can share a name), and the datapoint id:
        #   sensor.climatix_ic_ece2026b_boiler_temp_setpoint_1311
        # The slug comes from the bare caption, never the disambiguated name, so existing
        # entity ids survive a naming change.
        plant_id = entry.data[CONF_PLANT_ID]
        plant_short = plant_id.split("-", 1)[0]
        object_id = f"{DOMAIN}_{plant_short}_{desc['slug']}_{desc['pid']}"
        self.entity_id = async_generate_entity_id(f"{platform}.{{}}", object_id, hass=coordinator.hass)
        node = desc.get("node")
        if node:
            # One device per top-level tree node — the controller. Its display
            # name is built from the tree's raw caption by controller_device_name
            # (format and fallback in that docstring).
            identifier = controller_device_id(plant_id, node)
            name = controller_device_name(node["name"])
        else:
            # Overview-only datapoints stay on the plant hub, which keeps its
            # historical identity.
            identifier, name = plant_id, entry.title
        device: dict = {
            "identifiers": {(DOMAIN, identifier)},
            "manufacturer": MANUFACTURER,
            "model": "Climatix IC",
        }
        if coordinator.swept:
            # A device is named only when this load follows a Setup. On a
            # Startup the name is left out, so the device-registry update Home
            # Assistant runs on every entity add leaves the name — and any
            # user rename — untouched (ADR 0001: Startup only reads the
            # registry). Left out rather than passed as a sentinel: the
            # sentinel's import name differs between Home Assistant releases.
            device["name"] = name
        self._attr_device_info = DeviceInfo(**device)

    @property
    def _value(self):
        return self.coordinator.data.get(self._pid)
