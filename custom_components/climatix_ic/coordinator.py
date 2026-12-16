"""Data update coordinator for Climatix IC."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AuthError, ClimatixClient, ClimatixError
from .const import DOMAIN, LOGGER, active_descriptors

_NOTIFICATION_ID = "climatix_ic_setup"


class ClimatixCoordinator(DataUpdateCoordinator[dict]):
    """Logs in once, discovers datapoints once, then re-reads values every interval."""

    def __init__(
        self, hass: HomeAssistant, client: ClimatixClient, scan_interval: int, entry_id: str
    ) -> None:
        super().__init__(hass, LOGGER, name=DOMAIN, update_interval=timedelta(seconds=scan_interval))
        self.client = client
        self.descriptors: list[dict] | None = None
        self._entry_id = entry_id

    def _progress(self, done: int, total: int) -> None:
        """Surface the first-read sweep in the log and the notifications panel.

        Setup blocks on this sweep, so a large plant would otherwise look
        like a hang. The notification is dismissed once the sweep finishes;
        if reading fails it stays up and records where the sweep stopped
        (persistent notifications are in-memory, a restart clears them).
        """
        if done == 0:
            LOGGER.info("Detected %d datapoints, reading values", total)
            message = f"Detected {total} datapoints, reading values"
        else:
            LOGGER.info("Read %d/%d datapoints", done, total)
            message = f"Read {done}/{total} datapoints"
        persistent_notification.async_create(
            self.hass, message, title="Climatix IC", notification_id=_NOTIFICATION_ID
        )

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
                persistent_notification.async_dismiss(self.hass, _NOTIFICATION_ID)
            return await self.client.read_values(self._active(self.descriptors))
        except AuthError as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        except ClimatixError as e:
            raise UpdateFailed(str(e)) from e
        except Exception as e:  # network etc.
            raise UpdateFailed(str(e)) from e
