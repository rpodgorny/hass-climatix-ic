"""Config and options flow for Climatix IC."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .client import AuthError, ClimatixClient, Discovered, SweepResult
from .const import (
    CONF_PLANT_ID,
    CONF_SCAN_INTERVAL,
    CONF_TOTP_SECRET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    MIN_SCAN_INTERVAL,
    dialog_counts,
)

# User-facing strings live in BOTH strings.json and translations/en.json, which
# mirror each other: Home Assistant reads only the translation at runtime, so a
# string added to strings.json alone silently never appears (the 0.4.0b2 bug).
# Update both files whenever you touch a flow string.

# How often the progress step re-renders while the discovery sweep runs; a
# few seconds is as often as anyone reads it.
_PROGRESS_REFRESH_INTERVAL = 3.0

# The entry data keys a credentials form fills in.
_CREDENTIAL_KEYS = [CONF_USERNAME, CONF_PASSWORD, CONF_TOTP_SECRET]

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_TOTP_SECRET): str,
    }
)


class ClimatixConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow: credentials -> (pick plant) -> entry."""

    VERSION = 1

    def __init__(self) -> None:
        self._creds: dict[str, Any] = {}
        self._plants: list[dict] = []
        # The validated client, kept for the discovery sweep and handed to the
        # coordinator afterwards, so the plant is logged into exactly once.
        self._client: ClimatixClient | None = None
        self._plant: dict | None = None
        # The discovery sweep, which runs as a task so the dialog can show
        # progress instead of freezing on the form for minutes.
        self._discover_task: asyncio.Task | None = None
        # Sweep position for the progress step's placeholders.
        self._done = 0
        self._total: int | None = None
        self._last_refresh = 0.0
        # The sweep's failure, recorded by the task so the progress step can
        # hand over without raising into the flow manager.
        self._discover_error: str | None = None
        # A sweep failure, stashed so the credentials form it lands on shows
        # it exactly once — the hop's re-render re-enters that step and would
        # otherwise log in again and drop it.
        self._errors: dict[str, str] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = self._take_errors()
        if user_input is not None:
            client = ClimatixClient(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                user_input[CONF_TOTP_SECRET],
                session=async_create_clientsession(
                    self.hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False)
                ),
            )
            try:
                await client.login()
                plants = await client.list_plants()
            except AuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001 - surfaced to the user as a generic error
                LOGGER.exception("Climatix IC login failed")
                errors["base"] = "cannot_connect"
            else:
                if not plants:
                    errors["base"] = "no_plants"
                else:
                    self._creds = user_input
                    self._plants = plants
                    self._client = client
                    if len(plants) == 1:
                        return await self._start_discover(plants[0])
                    return await self.async_step_plant()
        return self.async_show_form(step_id="user", data_schema=USER_SCHEMA, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Triggered when stored credentials stop working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            client = ClimatixClient(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                user_input[CONF_TOTP_SECRET],
                session=async_create_clientsession(
                    self.hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False)
                ),
            )
            try:
                await client.login()
            except AuthError:
                errors["base"] = "invalid_auth"
            except Exception:  # noqa: BLE001
                LOGGER.exception("Climatix IC reauth failed")
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(entry, data_updates=user_input)
        return self.async_show_form(step_id="reauth_confirm", data_schema=USER_SCHEMA, errors=errors)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Re-run discovery of the entry's plant with the saved credentials.

        Started from the entry's menu (source reconfigure). The saved
        credentials log in again and the plant list is fetched; if they no
        longer work, the credentials form is shown, like reauth.

        A reconfigure keeps the entry's plant — there is no plant step. A
        resync never removes entities (ADR 0006), so pointing the entry at
        another plant would leave every entity of the old one behind; a
        different plant is a new entry. Credentials that cannot see the
        entry's plant land back on the credentials form.
        """
        entry = self._get_reconfigure_entry()
        errors = self._take_errors()
        if not user_input and errors:
            # The hop's re-render re-entered this step after a failed sweep;
            # show the failure once more instead of logging in again.
            return self.async_show_form(
                step_id="reconfigure", data_schema=USER_SCHEMA, errors=errors
            )
        # The first call arrives with no input (the dialog just opened);
        # a non-empty dict is a resubmission of the credentials form.
        if user_input:
            creds = {key: user_input[key] for key in _CREDENTIAL_KEYS}
        else:
            creds = {key: entry.data[key] for key in _CREDENTIAL_KEYS}
        client = ClimatixClient(
            creds[CONF_USERNAME],
            creds[CONF_PASSWORD],
            creds[CONF_TOTP_SECRET],
            session=async_create_clientsession(
                self.hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False)
            ),
        )
        try:
            await client.login()
            plants = await client.list_plants()
        except AuthError:
            errors["base"] = "invalid_auth"
        except Exception:  # noqa: BLE001
            LOGGER.exception("Climatix IC reconfigure failed")
            errors["base"] = "cannot_connect"
        else:
            plant = next(
                (p for p in plants if p["id"] == entry.data[CONF_PLANT_ID]), None
            )
            if plant is None:
                errors["base"] = "plant_not_found"
            else:
                self._client = client
                self._creds = creds
                return await self._start_discover(plant)
        return self.async_show_form(
            step_id="reconfigure", data_schema=USER_SCHEMA, errors=errors
        )

    async def async_step_plant(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            plant = next(p for p in self._plants if p["id"] == user_input[CONF_PLANT_ID])
            return await self._start_discover(plant)
        schema = vol.Schema(
            {vol.Required(CONF_PLANT_ID): vol.In({p["id"]: p["name"] for p in self._plants})}
        )
        return self.async_show_form(step_id="plant", data_schema=schema)

    async def _start_discover(self, plant: dict) -> ConfigFlowResult:
        """Check the plant is not configured yet, then read it with progress.

        The unique_id check comes first on purpose: an already-configured
        plant should abort in a moment, not after a full sweep of reading.
        Reconfiguring skips the check: its plant is always the entry's own,
        and the check would find that entry and abort.
        """
        await self.async_set_unique_id(plant["id"])
        if self.source != SOURCE_RECONFIGURE:
            self._abort_if_unique_id_configured()
        # The flow's client was built before the plant was known, and the
        # RemoteWeb session the sweep reads through is opened per plant.
        self._client.plant_id = plant["id"]
        self._plant = plant
        # Every attempt starts a sweep of its own. Without this, a retry after
        # a failed sweep would find the finished task and its error still in
        # place: no new sweep would start and the old error would come back.
        self._discover_task = None
        self._discover_error = None
        self._done, self._total, self._last_refresh = 0, None, 0.0
        return await self.async_step_discover()

    async def async_step_discover(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Read the plant's datapoints, showing progress while it works.

        The sweep is one request per datapoint — minutes on a large plant,
        far too long to block the form on — so it runs as a task and the
        dialog shows a progress step. _on_progress re-enters this step,
        through async_configure, to refresh the counts while the task runs.

        When the task finishes, this step may only hand over: the flow
        manager rejects any result other than show progress or show
        progress done from a progress step. The sweep's outcome is claimed
        in async_step_discovered, which the done hop lands on.
        """
        task = self._discover_task
        if task is None:
            task = self._discover_task = self.hass.async_create_task(self._async_discover())
            task.add_done_callback(self._on_discover_done)
        if not task.done():
            return self._progress_result()
        return self.async_show_progress_done(next_step_id="discovered")

    async def async_step_discovered(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show what the sweep found; write the entry on the user's POST.

        Reached through the progress step's done hop. The task records its
        own failure instead of raising — an exception would travel with the
        hop into the flow manager — so a failed sweep lands back on a
        credentials form; a reconfigure flow keeps its own step id there,
        so its resubmission cannot land in the add flow.

        The success path stops at a confirmation form rather than writing
        the entry right away. The flow manager drops the flow the moment a
        step returns abort or create-entry, and the frontend polls a
        progress step through event-driven GETs — one of those GETs lands
        after the flow is gone and 404s into an "Invalid flow specified"
        error dialog, even though the entry was written. Keeping the flow
        alive until the user's own POST — whose response renders the finish
        — removes the race entirely; the hop's progress event re-renders the
        dialog onto this form.

        The form states what the entity set will be — found = enabled +
        disabled, with failed called out as a subset of enabled that polling
        will retry — so the numbers add up before the user commits. On a
        reconfigure the existing entities keep their state, so the counts are
        taken against the registry rather than from the sweep alone.
        """
        if self._discover_error:
            self._errors = {"base": self._discover_error}
            return self.async_show_form(
                step_id="reconfigure" if self.source == SOURCE_RECONFIGURE else "user",
                data_schema=USER_SCHEMA,
                errors=self._errors,
            )
        result = self._discover_task.result()
        if user_input is None:
            if self.source == SOURCE_RECONFIGURE:
                entry_id = self._get_reconfigure_entry().entry_id
                existing = er.async_entries_for_config_entry(
                    er.async_get(self.hass), entry_id
                )
            else:
                entry_id, existing = None, []
            found, enabled, disabled, failed = dialog_counts(
                result.descriptors, result.empty, result.failed, entry_id, existing
            )
            return self.async_show_form(
                step_id="discovered",
                data_schema=vol.Schema({}),
                description_placeholders={
                    "count": str(found),
                    "enabled": str(enabled),
                    "disabled": str(disabled),
                    "failed": str(failed),
                },
            )
        if self.source == SOURCE_RECONFIGURE:
            self._stash_descriptors(result)
            # The reload picks up the stashed client and descriptors, so the
            # reconfigured entry does not sweep the plant a second time.
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(),
                title=self._plant["name"],
                data_updates=self._creds,
            )
        return await self._create(self._plant, result)

    def _progress_result(self) -> ConfigFlowResult:
        # Two phases. Before the device tree is read there is no total yet,
        # and a "0 of …" counter reads like a stall — say what the sweep is doing
        # and warn that listing can take a while. Once the total is known the
        # counter carries the whole message; the slowness is visible, so the
        # warning is dropped with it.
        if self._total is None:
            return self.async_show_progress(
                step_id="discover",
                progress_action="listing",
                progress_task=self._discover_task,
            )
        return self.async_show_progress(
            step_id="discover",
            progress_action="reading",
            progress_task=self._discover_task,
            description_placeholders={"done": str(self._done), "total": str(self._total)},
        )

    async def _async_discover(self) -> SweepResult | None:
        """Run the sweep, recording any failure for the terminal step."""
        try:
            return await self._client.sweep(on_progress=self._on_progress)
        except Exception:  # noqa: BLE001 - surfaced to the user as a flow error
            LOGGER.exception("Climatix IC discovery failed")
            self._discover_error = "cannot_connect"
            return None

    @callback
    def _on_discover_done(self, task: asyncio.Task) -> None:
        """Hand the flow on the moment the sweep finishes.

        The progress refreshes re-enter the flow while the sweep runs, but
        the last one may fire before the sweep ends; without this hop the
        dialog would sit on the finished progress step until a stray refresh
        re-enters the flow — or forever.
        """
        self.hass.async_create_task(self._async_hop())

    async def _async_hop(self) -> None:
        """Re-enter the flow so the progress step hands over to its result."""
        try:
            await self.hass.config_entries.flow.async_configure(flow_id=self.flow_id)
        except UnknownFlow:
            pass  # the user closed the dialog; the sweep's result is dropped

    def _take_errors(self) -> dict[str, str]:
        """The sweep's failure, shown once on the credentials form it lands on."""
        errors, self._errors = self._errors, {}
        return errors

    def _on_progress(self, done: int, total: int) -> None:
        """Note the sweep's position and re-render the dialog, at most every
        few seconds. client.sweep is async, so this runs on the event loop —
        no thread hop needed, unlike a scan that runs in an executor."""
        self._done, self._total = done, total
        now = self.hass.loop.time()
        if now - self._last_refresh < _PROGRESS_REFRESH_INTERVAL:
            return
        self._last_refresh = now
        self.hass.async_create_task(self._async_refresh())

    async def _async_refresh(self) -> None:
        """Re-enter the progress step so the dialog picks up the new counts."""
        if self._discover_task is not None and self._discover_task.done():
            return  # the sweep is over; the done hop hands the flow on
        try:
            await self.hass.config_entries.flow.async_configure(flow_id=self.flow_id)
        except UnknownFlow:
            pass  # the user closed the dialog; the task's result is dropped

    def _stash_descriptors(self, result: SweepResult) -> None:
        """Hand the client and the sweep's findings to the entry setup.

        Keyed by plant: async_setup_entry pops it, so the entry's first
        refresh neither logs in nor sweeps the plant again, and the sweep's
        empty and failed sets travel with it for the pre-disable pass and the
        retry queue. Call it only once the flow is certain to set the entry
        up: a stash no setup pops would be taken for a fresh sweep by that
        plant's next plain reload.
        """
        discovered = self.hass.data.setdefault(DOMAIN, {}).setdefault("discovered", {})
        discovered[self._plant["id"]] = Discovered(self._client, result)

    async def _create(self, plant: dict, result: SweepResult) -> ConfigFlowResult:
        await self.async_set_unique_id(plant["id"])
        # Another flow may have configured this plant while the sweep ran.
        # Abort before stashing, or that entry's next reload would pop it.
        self._abort_if_unique_id_configured()
        self._stash_descriptors(result)
        return self.async_create_entry(
            title=plant["name"], data={**self._creds, CONF_PLANT_ID: plant["id"]}
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return ClimatixOptionsFlow()


class ClimatixOptionsFlow(OptionsFlow):
    """Just the poll interval for now."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        schema = vol.Schema(
            {vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(int, vol.Range(min=MIN_SCAN_INTERVAL))}
        )
        return self.async_show_form(step_id="init", data_schema=schema)

