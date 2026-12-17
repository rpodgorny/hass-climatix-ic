"""Data update coordinator for Climatix IC."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AuthError, ClimatixClient, ClimatixError
from .const import DOMAIN, LOGGER, TREE_SLICE_WIDTH, active_descriptors, poll_read_set


class ClimatixCoordinator(DataUpdateCoordinator[dict]):
    """Logs in once, discovers the plant once, then polls in two tiers.

    Every poll reads the whole overview tier plus a rotating slice of the tree
    tier (const.TREE_SLICE_WIDTH), so polling fits the scan interval no matter
    how large the tree is. After a restart that loaded a persisted catalog, the
    next poll is a one-time catch-up that reads the whole tree tier, so no
    entity sits behind "unknown" for a full slice cycle.
    """

    def __init__(
        self, hass: HomeAssistant, client: ClimatixClient, scan_interval: int, entry_id: str,
        descriptors: list[dict] | None = None, retry: list[int] | None = None,
        catch_up: bool = False,
    ) -> None:
        super().__init__(hass, LOGGER, name=DOMAIN, update_interval=timedelta(seconds=scan_interval))
        self.client = client
        # Descriptors the config flow's sweep already read, or the catalog
        # persisted with the entry; None means the first refresh has to
        # discover the plant itself (the upgrade path).
        self.descriptors: list[dict] | None = descriptors
        # Tree-tier datapoints that never read successfully (the sweep's
        # failures). They jump the slice until they have read once. The tier
        # filter keeps that invariant for every caller — poll_read_set only
        # retries tree-tier pids anyway.
        tree_pids = {d["pid"] for d in (descriptors or []) if d["tier"] == "tree"}
        self._retry_pids: list[int] = [p for p in (retry or []) if p in tree_pids]
        # One-time whole-tree read after a restart on a persisted catalog.
        self._catch_up = catch_up
        self._cursor = 0
        self._polls = 0
        self._entry_id = entry_id
        # Set when this coordinator ran the discovery sweep itself; the entry
        # setup uses them for the pre-disable pass and the catalog.
        self.swept = False
        self.sweep_empty: set[int] | None = None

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
                # Nothing was handed over and nothing was persisted: the first
                # refresh discovers the whole plant.
                result = await self.client.sweep(on_progress=self._progress)
                self.descriptors = result.descriptors
                self.swept = True
                self.sweep_empty = result.empty
                self._retry_pids = [
                    d["pid"] for d in result.descriptors
                    if d["pid"] in result.failed and d["tier"] == "tree"
                ]
            # First refresh on descriptors a sweep just produced — handed over
            # by the config flow, or swept above: the sweep cache holds every
            # value, so hand them all to the entities (they are born with
            # values) and give the sweep's fused-out datapoints one more read.
            # No catch-up is scheduled on these paths — the cache is complete —
            # which is what `not self._catch_up` identifies.
            if self.descriptors is not None and not self._catch_up and self._polls == 0:
                values = await self.client.read_values(self.descriptors)
                data = dict(self.data or {})
                data.update(values)
                self._polls += 1
                return data
            active = self._active(self.descriptors)
            catch_up = self._catch_up and self._polls >= 1
            if self._catch_up and not catch_up:
                # First refresh after a restart on a persisted catalog: the
                # blocking read stays overview-tier-only — fast, and bad
                # credentials still surface as a setup error. The next poll is
                # the catch-up that refreshes the tree tier in the background.
                read_set = [d for d in active if d["tier"] == "overview"]
            else:
                # The catch-up fires on the poll after the blocking first read,
                # so setup stays fast and the catch-up runs in the background.
                read_set, self._cursor = poll_read_set(
                    active, self._cursor, self._retry_pids, TREE_SLICE_WIDTH, catch_up
                )
            values = await self.client.read_values(read_set)
            # The catch-up is spent only once the read it covers succeeded: a
            # session-level failure must not burn it, or the tree tier sits
            # behind stale values for a full slice cycle.
            if catch_up:
                self._catch_up = False
            # Stale beats unknown: datapoints outside this read set — and ones
            # whose read failed — keep the value the last poll produced.
            data = dict(self.data or {})
            data.update(values)
            # A retried datapoint leaves the queue once it has read successfully;
            # one that was disabled in the meantime leaves too.
            active_pids = {d["pid"] for d in active}
            self._retry_pids = [
                p for p in self._retry_pids if p in active_pids and p not in values
            ]
            self._polls += 1
            return data
        except AuthError as e:
            raise ConfigEntryAuthFailed(str(e)) from e
        except ClimatixError as e:
            raise UpdateFailed(str(e)) from e
        except Exception as e:  # network etc.
            raise UpdateFailed(str(e)) from e
