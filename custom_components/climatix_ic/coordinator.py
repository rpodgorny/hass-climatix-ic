"""Data update coordinator for Climatix IC."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import AuthError, ClimatixClient, ClimatixError
from .const import (
    CONF_PLANT_ID,
    CONF_TOTP_SECRET,
    DOMAIN,
    LOGGER,
    TREE_SLICE_WIDTH,
    active_descriptors,
    poll_read_set,
)


def client_from(hass: HomeAssistant, data: Mapping[str, Any]) -> ClimatixClient:
    """The client for a set of credentials: an entry's data, or a form's input.

    The one place a client is built, so the config flow and the entry load
    cannot drift apart. The plant id is absent while the flow has not picked
    a plant yet.
    """
    return ClimatixClient(
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        data[CONF_TOTP_SECRET],
        data.get(CONF_PLANT_ID),
        # A dedicated session, not the shared one: the whole login is
        # cookie-based, so its jar must not be shared with other integrations.
        # Unquoted cookies: see the client module's docstring.
        session=async_create_clientsession(
            hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False)
        ),
    )


class ClimatixCoordinator(DataUpdateCoordinator[dict]):
    """Logs in once and polls in two tiers; the datapoint set it polls is
    handed over by the entry load, never swept here.

    Every poll reads the whole overview tier plus a rotating slice of the tree
    tier (const.TREE_SLICE_WIDTH), so polling fits the scan interval no matter
    how large the tree is. After a Startup, which loads a persisted catalog, the
    next poll is a one-time catch-up that reads the whole tree tier, so no
    entity sits behind "unknown" for a full slice cycle.
    """

    def __init__(
        self, hass: HomeAssistant, client: ClimatixClient, scan_interval: int, entry_id: str,
        descriptors: list[dict], retry: list[int] | None = None,
        catch_up: bool = False,
    ) -> None:
        super().__init__(hass, LOGGER, name=DOMAIN, update_interval=timedelta(seconds=scan_interval))
        self.client = client
        # The working set: descriptors a Setup's sweep produced, or the
        # persisted catalog intersected with the registry (a Startup). The
        # coordinator never sweeps.
        self.descriptors: list[dict] = descriptors
        # Tree-tier datapoints that never read successfully (the sweep's
        # failures). They jump the slice until they have read once. The tier
        # filter keeps that invariant for every caller — poll_read_set only
        # retries tree-tier pids anyway.
        tree_pids = {d["pid"] for d in descriptors if d["tier"] == "tree"}
        self._retry_pids: list[int] = [p for p in (retry or []) if p in tree_pids]
        # One-time whole-tree read after a Startup.
        self._catch_up = catch_up
        # The stable inverse of _catch_up, captured once at construction: True
        # when this load follows a Setup, False on a Startup. Entities read it
        # to decide whether to assert their device display names — only a
        # Setup may name a device, so a Startup passes Undefined and leaves
        # the registry untouched (ADR 0001).
        self.swept = not catch_up
        self._cursor = 0
        self._polls = 0
        self._entry_id = entry_id

    def _active(self, descriptors: list[dict]) -> list[dict]:
        """Drop datapoints whose entity is missing or disabled, however that
        happened — no entity, no reads."""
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
            # First refresh after a Setup, on the descriptors its sweep just
            # produced: the sweep cache holds every value, so hand
            # them all to the entities (they are born with values) and give the
            # sweep's fused-out datapoints one more read. No catch-up is
            # scheduled on this path — the cache is complete — which is what
            # `not self._catch_up` identifies.
            if not self._catch_up and self._polls == 0:
                values = await self.client.read_values(self.descriptors)
                data = dict(self.data or {})
                data.update(values)
                self._polls += 1
                return data
            active = self._active(self.descriptors)
            catch_up = self._catch_up and self._polls >= 1
            if self._catch_up and not catch_up:
                # First refresh of a Startup: the blocking read stays
                # overview-tier-only — fast, and bad credentials still fail
                # the entry load. The next poll is the catch-up that refreshes
                # the tree tier in the background; the entry load requests it
                # as soon as the entities exist.
                read_set = [d for d in active if d["tier"] == "overview"]
            else:
                # The catch-up fires on the poll after the blocking first read,
                # so Startup stays fast and the catch-up runs in the background.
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
