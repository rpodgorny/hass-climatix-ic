"""Data update coordinator for Climatix IC."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AuthError, ClimatixClient, ClimatixError
from .const import DOMAIN, LOGGER, active_descriptors


class ClimatixCoordinator(DataUpdateCoordinator[dict]):
    """Logs in once, discovers datapoints once, then re-reads values every interval."""

    def __init__(
        self, hass: HomeAssistant, client: ClimatixClient, scan_interval: int, entry_id: str,
        descriptors: list[dict] | None = None,
    ) -> None:
        super().__init__(hass, LOGGER, name=DOMAIN, update_interval=timedelta(seconds=scan_interval))
        self.client = client
        # Descriptors the config flow already read on a fresh setup; None
        # means the first poll has to discover them.
        self.descriptors: list[dict] | None = descriptors
        self._entry_id = entry_id

    def _progress(self, done: int, total: int) -> None:
        """Log the first-poll read sweep: setup blocks on it, so a large plant
        would otherwise look like a hang rather than slow progress."""
        if done == 0:
            LOGGER.info("Detected %d datapoints, reading values", total)
        else:
            LOGGER.info("Read %d/%d datapoints", done, total)

    def _active(self, descriptors: list[dict]) -> list[dict]:
        """Drop datapoints whose entity is disabled, however that happened."""
        registry = er.async_get(self.hass)
        # async_entries_for_config_entry uses the registry's per-entry index
        # instead of walking every entity in the instance; active_descriptors
        # still re-checks config_entry_id as defence.
        return active_descriptors(
            descriptors,
            self._entry_id,
            er.async_entries_for_config_entry(registry, self._entry_id),
        )

    async def _async_update_data(self) -> dict:
        try:
            if self.descriptors is None:
                # discover() authenticates and opens the plant session itself.
                # It reads every overview datapoint once to classify it (a
                # sample value is needed), so disabled datapoints are read on
                # the first poll; the _active() skip applies to later polls.
                self.descriptors = await self.client.discover(on_progress=self._progress)
            return await self.client.read_values(self._active(self.descriptors))
        except AuthError as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        except ClimatixError as e:
            raise UpdateFailed(str(e)) from e
        except Exception as e:  # network etc.
            raise UpdateFailed(str(e)) from e
