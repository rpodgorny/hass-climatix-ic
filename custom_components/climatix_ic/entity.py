"""Shared entity base for Climatix IC."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import async_generate_entity_id
from homeassistant.helpers.typing import Undefined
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
            # (format and fallback in that docstring). It is asserted only when
            # this setup is a provisioning sweep; on a restart the name stays
            # Undefined, so the device-registry re-resolution HA runs on every
            # entity add is a no-op: the controller and any user rename are left
            # untouched (Decision 16: Startup only reads the registry).
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, controller_device_id(plant_id, node))},
                name=controller_device_name(node["name"]) if coordinator.swept else Undefined,
                manufacturer=MANUFACTURER,
                model="Climatix IC",
            )
        else:
            # Overview-only datapoints stay on the plant hub, which keeps its
            # historical identity. Its name is asserted on a sweep like the
            # controller names; a restart leaves it alone.
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, plant_id)},
                name=entry.title if coordinator.swept else Undefined,
                manufacturer=MANUFACTURER,
                model="Climatix IC",
            )

    @property
    def _value(self):
        return self.coordinator.data.get(self._pid)
