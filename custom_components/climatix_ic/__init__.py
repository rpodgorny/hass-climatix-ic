"""The Climatix IC integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant

import aiohttp
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.entity_registry import RegistryEntryDisabler

from .client import ClimatixClient
from .const import (
    CONF_DESCRIPTORS,
    CONF_PLANT_ID,
    CONF_SCAN_INTERVAL,
    CONF_TOTP_SECRET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    controller_device_id,
    datapoint_uid,
)
from .coordinator import ClimatixCoordinator

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

type ClimatixConfigEntry = ConfigEntry[ClimatixCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: ClimatixConfigEntry) -> bool:
    """Set up Climatix IC from a config entry."""
    # A fresh setup or a reconfigure hands over the client and everything the
    # config flow's sweep read (client.sweep). A restart instead loads the
    # catalog persisted with the entry: no tree walk, no classification reads,
    # and the next poll catches the tree tier up in one go.
    stashed = (
        hass.data.get(DOMAIN, {}).get("discovered", {}).pop(entry.data[CONF_PLANT_ID], None)
    )
    if stashed is not None:
        client = stashed.client
        descriptors = stashed.sweep.descriptors
        empty, failed = stashed.sweep.empty, stashed.sweep.failed
        catch_up = False
    else:
        client = ClimatixClient(
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            entry.data[CONF_TOTP_SECRET],
            entry.data[CONF_PLANT_ID],
            # A dedicated session, not the shared one: the whole login is
            # cookie-based, so its jar must not be shared with other integrations.
            session=async_create_clientsession(
                hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False)
            ),
        )
        persisted = entry.data.get(CONF_DESCRIPTORS)
        descriptors = persisted or None
        empty = failed = None
        catch_up = persisted is not None
    scan = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    coordinator = ClimatixCoordinator(
        hass, client, scan, entry.entry_id,
        descriptors=descriptors, retry=failed, catch_up=catch_up,
    )
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    swept = stashed is not None or coordinator.swept
    first_catalog = not entry.data.get(CONF_DESCRIPTORS)
    if swept:
        # Persist the catalog so the next restart skips the sweep. This runs
        # before the options listener is registered below: async_update_entry
        # fires update_listeners, so persisting after the listener exists
        # would reload the entry and tear down the entities this setup just
        # built.
        await hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DESCRIPTORS: coordinator.descriptors}
        )
    entry.async_on_unload(entry.add_update_listener(_reload_on_options))

    registry = er.async_get(hass)
    # Snapshot before the platforms create anything: the cleanup below must
    # never touch entities that already existed — their registry state is the
    # user's curation, however it got there.
    before = {
        e.unique_id: e.entity_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.unique_id
    }
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The platforms waited for their entity-add tasks, so the registry now
    # knows every entity of this entry, and its device.

    if swept:
        # A sweep ran this session (fresh setup, reconfigure, or the upgrade
        # path's first refresh): apply what it found.
        _apply_predisable(
            registry, entry, before,
            empty if empty is not None else coordinator.sweep_empty,
        )
        _remove_vanished(registry, entry, before, coordinator.descriptors)
    if first_catalog:
        # First setup with a catalog (the upgrade, or a fresh entry): entities
        # created before controllers existed as devices all sit on the plant
        # hub, and HA never reassigns an existing registry entry's device, so
        # move them to their controller here. Idempotent — anything already on
        # the right device is left alone. The gate was captured before the
        # catalog was persisted above.
        _migrate_devices(hass, entry, registry, coordinator.descriptors)
    return True


def _apply_predisable(
    registry: er.EntityRegistry,
    entry: ClimatixConfigEntry,
    before: dict[str, str],
    empty: set[int] | None,
) -> None:
    """Disable the entities of datapoints that read no value.

    Only entities this setup just created (not in `before`) and only while
    they are enabled — an existing entity's registry state is the user's
    choice and is never overridden. A read error never gets here: the sweep
    pre-disables only datapoints that read successfully and returned nothing.
    Re-enabling is the user's from the standard entity UI; it reloads the
    entry, and the datapoint rides the slow tier like any other.
    """
    if not empty:
        return
    empty_uids = {datapoint_uid(entry.entry_id, pid) for pid in empty}
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg.unique_id in empty_uids and reg.unique_id not in before and not reg.disabled_by:
            registry.async_update_entity(reg.entity_id, disabled_by=RegistryEntryDisabler.INTEGRATION)


def _remove_vanished(
    registry: er.EntityRegistry,
    entry: ClimatixConfigEntry,
    before: dict[str, str],
    descriptors: list[dict],
) -> None:
    """Drop registry entries for datapoints that left the plant.

    Only ever after a sweep — the fresh catalog is authoritative then. A
    restart loads the persisted catalog without sweeping and removes nothing;
    the resync point is reconfigure, not the restart.
    """
    current = {datapoint_uid(entry.entry_id, d["pid"]) for d in descriptors}
    for uid, entity_id in before.items():
        if uid not in current:
            registry.async_remove(entity_id)


def _migrate_devices(
    hass: HomeAssistant,
    entry: ClimatixConfigEntry,
    registry: er.EntityRegistry,
    descriptors: list[dict],
) -> None:
    """Move existing entities to the device their datapoint belongs to.

    The upgrade's five overview-and-tree datapoints (and any other entity
    created before its controller existed as a device) sit on the plant hub;
    HA's registry applies device info only when an entry is created, so the
    move happens here, on unique-id match.
    """
    by_uid = {datapoint_uid(entry.entry_id, d["pid"]): d for d in descriptors}
    dev_reg = dr.async_get(hass)
    plant_id = entry.data[CONF_PLANT_ID]
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        desc = by_uid.get(reg.unique_id) if reg.unique_id else None
        node = desc.get("node") if desc else None
        if not node:
            continue  # hub datapoints, and anything the catalog does not know
        device = dev_reg.async_get_device(
            identifiers={(DOMAIN, controller_device_id(plant_id, node))}
        )
        if device and reg.device_id != device.id:
            registry.async_update_entity(reg.entity_id, device_id=device.id)


async def async_unload_entry(hass: HomeAssistant, entry: ClimatixConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _reload_on_options(hass: HomeAssistant, entry: ClimatixConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
