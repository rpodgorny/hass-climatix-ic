"""Data update coordinator for Climatix IC."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AuthError, ClimatixClient, ClimatixError
from .const import DOMAIN, LOGGER


class ClimatixCoordinator(DataUpdateCoordinator[dict]):
    """Logs in once, discovers datapoints once, then re-reads values every interval."""

    def __init__(self, hass: HomeAssistant, client: ClimatixClient, scan_interval: int) -> None:
        super().__init__(hass, LOGGER, name=DOMAIN, update_interval=timedelta(seconds=scan_interval))
        self.client = client
        self.descriptors: list[dict] | None = None

    async def _async_update_data(self) -> dict:
        try:
            if self.descriptors is None:
                # discover() authenticates and opens the plant session itself.
                self.descriptors = await self.client.discover()
            return await self.client.read_values(self.descriptors)
        except AuthError as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        except ClimatixError as e:
            raise UpdateFailed(str(e)) from e
        except Exception as e:  # network etc.
            raise UpdateFailed(str(e)) from e
