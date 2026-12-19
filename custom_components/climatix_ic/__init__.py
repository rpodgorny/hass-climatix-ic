"""The Climatix IC integration."""

from __future__ import annotations

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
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
    LOGGER,
    datapoint_uid,
    entity_key,
    unbacked_entity_ids,
)
from .coordinator import ClimatixCoordinator

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

type ClimatixConfigEntry = ConfigEntry[ClimatixCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: ClimatixConfigEntry) -> bool:
    """Set up Climatix IC from a config entry."""
    registry = er.async_get(hass)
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
        if not persisted:
            # No catalog: this entry's plant was never swept (a pre-0.4 entry,
            # or a setup that crashed before persisting). Setup never
            # discovers — reconfigure is the only flow that sweeps and
            # provisions, so point the user there instead of guessing.
            LOGGER.error(
                "No datapoint catalog for plant %s — run Reconfigure to "
                "discover the plant and create its entities",
                entry.data[CONF_PLANT_ID],
            )
            return False
        # A restart reads the catalog; it never creates entities. The working
        # set is the catalog intersected with the registry — a datapoint whose
        # entity is gone is skipped, never recreated (Decision 16).
        existing = {
            (e.domain, e.unique_id)
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        }
        descriptors = [
            d for d in persisted if entity_key(entry.entry_id, d) in existing
        ]
        missing = len(persisted) - len(descriptors)
        if missing:
            LOGGER.warning(
                "%d catalog datapoints have no entity — Reconfigure to "
                "provision them",
                missing,
            )
        empty = failed = None
        catch_up = True
    scan = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    coordinator = ClimatixCoordinator(
        hass, client, scan, entry.entry_id,
        descriptors=descriptors, retry=failed, catch_up=catch_up,
    )
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    swept = stashed is not None
    if swept:
        # Persist the catalog so the next restart skips the sweep. This runs
        # before the options listener is registered below: async_update_entry
        # fires update_listeners, so persisting after the listener exists
        # would reload the entry and tear down the entities this setup just
        # built.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DESCRIPTORS: coordinator.descriptors}
        )
    entry.async_on_unload(entry.add_update_listener(_reload_on_options))

    # Snapshot before the platforms create anything: the pre-disable pass
    # below must never touch entities that already existed — their registry
    # state is the user's curation, however it got there.
    before = [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.unique_id
    ]
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The platforms waited for their entity-add tasks, so the registry now
    # knows every entity of this entry, and its device.

    if swept:
        # A sweep ran this session (fresh setup or reconfigure): apply what it
        # found. A restart never reaches here — it reads the catalog and
        # changes nothing.
        _apply_predisable(registry, entry, before, empty)
        _warn_unbacked(entry, before, coordinator.descriptors)
    if catch_up:
        # The first refresh above read the overview tier only. Ask for the
        # catch-up poll now instead of leaving it to the scan interval, or
        # the tree tier's entities sit at "unknown" for a whole interval
        # before the read even starts (ADR 0002). A background task: the read
        # takes minutes and must not hold up Home Assistant's startup; it is
        # cancelled if the entry unloads first.
        entry.async_create_background_task(
            hass, coordinator.async_refresh(), "climatix_ic catch-up poll"
        )
    return True


def _apply_predisable(
    registry: er.EntityRegistry,
    entry: ClimatixConfigEntry,
    before: list[er.RegistryEntry],
    empty: set[int] | None,
) -> None:
    """Disable the entities of datapoints that read no value.

    Only entities this setup just created (not in `before`, the entities that
    existed before it) and only while
    they are enabled — an existing entity's registry state is the user's
    choice and is never overridden. A read error never gets here: the sweep
    pre-disables only datapoints that read successfully and returned nothing.
    Re-enabling is the user's from the standard entity UI; it reloads the
    entry, and the datapoint rides the slow tier like any other.
    """
    if not empty:
        return
    empty_uids = {datapoint_uid(entry.entry_id, pid) for pid in empty}
    existed = {e.entity_id for e in before}
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg.unique_id in empty_uids and reg.entity_id not in existed and not reg.disabled_by:
            registry.async_update_entity(reg.entity_id, disabled_by=RegistryEntryDisabler.INTEGRATION)


def _warn_unbacked(
    entry: ClimatixConfigEntry,
    before: list[er.RegistryEntry],
    descriptors: list[dict],
) -> None:
    """Name the entities the fresh catalog no longer backs.

    Their datapoint left the plant, or moved to another platform. A Setup
    only adds entities: these stay in the registry with their recorder
    history, shown by Home Assistant as no longer provided, until the user
    deletes them (ADR 0006). The log is where the user learns which they are.
    """
    unbacked = unbacked_entity_ids(descriptors, entry.entry_id, before)
    if unbacked:
        LOGGER.warning(
            "%d entities are no longer backed by plant %s and were kept; "
            "delete them by hand if you do not need their history: %s",
            len(unbacked),
            entry.data[CONF_PLANT_ID],
            ", ".join(sorted(unbacked)),
        )


async def async_unload_entry(hass: HomeAssistant, entry: ClimatixConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _reload_on_options(hass: HomeAssistant, entry: ClimatixConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
