"""The Climatix IC integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_DESCRIPTORS,
    CONF_PLANT_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    provisioned_descriptors,
    unbacked_entity_ids,
)
from .coordinator import ClimatixCoordinator, client_from

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

type ClimatixConfigEntry = ConfigEntry[ClimatixCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: ClimatixConfigEntry) -> bool:
    """Set up Climatix IC from a config entry."""
    registry = er.async_get(hass)
    # A Setup (the initial config flow or a reconfigure) hands over the client
    # and everything its sweep read (client.sweep). A Startup instead loads
    # the catalog persisted with the entry: no tree walk, no classification
    # reads, and the next poll catches the tree tier up in one go.
    stashed = (
        hass.data.get(DOMAIN, {}).get("discovered", {}).pop(entry.data[CONF_PLANT_ID], None)
    )
    if stashed is not None:
        client = stashed.client
        descriptors = stashed.sweep.descriptors
        empty, failed = stashed.sweep.empty, stashed.sweep.failed
        catch_up = False
    else:
        client = client_from(hass, entry.data)
        persisted = entry.data.get(CONF_DESCRIPTORS)
        if not persisted:
            # No catalog: this entry's plant was never swept (an entry made
            # before 0.4, or a Setup that crashed before persisting). Startup
            # never sweeps — a Setup is the only flow that sweeps and
            # provisions — so fail the load with the way out in the message:
            # Home Assistant shows it on the entry itself, where the
            # Reconfigure command is.
            raise ConfigEntryError(
                "The plant's datapoints have not been read yet. Run "
                "Reconfigure from this entry's menu to read the plant and "
                "create its entities."
            )
        # Startup reads the catalog; it never creates entities, so it works
        # with the datapoints that still have one (ADR 0001).
        descriptors = provisioned_descriptors(
            persisted,
            entry.entry_id,
            er.async_entries_for_config_entry(registry, entry.entry_id),
        )
        missing = len(persisted) - len(descriptors)
        if missing:
            LOGGER.warning(
                "%d catalog datapoints have no entity — Reconfigure to "
                "provision them",
                missing,
            )
        empty, failed = set(), None
        catch_up = True
    scan = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    coordinator = ClimatixCoordinator(
        hass, client, scan, entry.entry_id,
        descriptors=descriptors, empty=empty, retry=failed, catch_up=catch_up,
    )
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    swept = stashed is not None
    if swept:
        # Persist the catalog so the next Startup skips the sweep.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DESCRIPTORS: coordinator.descriptors}
        )
    # The listener exists for the options (the scan interval). An entry
    # update that leaves them alone — a reconfigure or a reauth storing new
    # credentials — is reloaded by the flow that made it; reloading here as
    # well would follow that Setup's load with a Startup, which throws the
    # sweep's values away and reads the whole tree tier again.
    loaded_options = dict(entry.options)

    async def reload_on_options(hass: HomeAssistant, entry: ClimatixConfigEntry) -> None:
        if dict(entry.options) != loaded_options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(reload_on_options))

    # Snapshot before the platforms create anything: the entities that
    # existed before this load, for the unbacked-entity report below.
    before = [
        e
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.unique_id
    ]
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if swept:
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
