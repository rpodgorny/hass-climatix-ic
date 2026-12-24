"""Headless Climatix IC client (async).

No browser: Azure B2C login + TOTP over aiohttp, then reads datapoints from the
RemoteWeb `getDp` JSON endpoint and enumerates the plant's device tree via
`getMenuAndDataPointList`. Nothing here imports Home Assistant, so it can be
unit-tested and reused standalone.

The session is passed in and must be a *dedicated* one — the whole login is
cookie-based (B2C tenant cookies, .AspNet.ApplicationCookie, then a RemoteWeb
SessionId), so sharing Home Assistant's common session would put this service's
auth cookies in the same jar as every other integration's. Use
`async_create_clientsession`, not `async_get_clientsession`.

That session must also be built with `aiohttp.CookieJar(quote_cookie=False)`.
aiohttp quotes cookie values containing characters like `+`, `/` and `=`, which
Azure B2C's encrypted `x-ms-cpim-*` cookies are full of; it then cannot decrypt
its own cookie and answers the login POST with a bare `400 Bad Request` and no
explanation. `requests` never quoted them, which is the only reason the
blocking version worked. `session_for` below builds a correct session.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

import aiohttp
import yarl

from .const import LOGGER, assign_names

WWW = "https://www.climatixic.com"
B2C = "https://login.climatixic.com"
EXTLOGIN = f"{WWW}/Account/ExternalLogin?provider=climatixid&locale=en-US&username="

# known-stable RemoteWeb id, only used if LaunchWebAccess stops advertising it
DEFAULT_REMOTE = "4d2424c8-6e1d-4680-9ba2-b9a53329faa4"


def session_for(**kwargs) -> aiohttp.ClientSession:
    """A session configured the way this service needs.

    Standalone callers should use this. Inside Home Assistant, pass the same
    cookie jar to `async_create_clientsession` — see the module docstring for
    why `quote_cookie=False` is not optional.
    """
    kwargs.setdefault("headers", {"User-Agent": "Mozilla/5.0"})
    return aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(quote_cookie=False), **kwargs
    )


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


class ClimatixError(Exception):
    """Base error."""


class AuthError(ClimatixError):
    """Bad credentials or TOTP - not retryable without new input."""


class SessionExpired(ClimatixError):
    """The RemoteWeb/app session went stale; re-login and retry."""


_last_totp_counter: int | None = None


async def totp(secret: str) -> str:
    """Current 6-digit TOTP for a base32 secret.

    Casing, spaces, dashes and pasted "=" padding are formatting, not part of
    the secret's value: Climatix's MFA screen shows the key in lowercase, and
    QR tools hand it out grouped or padded. Wrong characters still fail in
    b32decode and surface as an AuthError.

    Never returns a code from a window already used in this process: the server rejects
    a re-used code as a replay, and two logins can happen seconds apart (config flow
    validates, then the coordinator's first refresh logs in again). So wait for the next
    window if this one was already consumed, and avoid the tail where it could expire
    mid-login.

    The wait is `asyncio.sleep`: this runs on the event loop, and a blocking
    sleep here would stall every other integration for up to thirty seconds.
    """
    global _last_totp_counter
    counter = int(time.time() // 30)
    if counter == _last_totp_counter or time.time() % 30 > 27:
        await asyncio.sleep(30 - time.time() % 30 + 0.5)  # into the next window
        counter = int(time.time() // 30)
    _last_totp_counter = counter
    cleaned = re.sub(r"[\s=-]+", "", secret).upper()
    key = base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 15
    return str((struct.unpack(">I", h[o : o + 4])[0] & 0x7FFFFFFF) % 10**6).zfill(6)


def describe(caption: str, value: str | None, unit: str) -> dict:
    """Map a datapoint to a HA entity descriptor from its unit and a sample value."""
    if unit:
        return {
            "component": "sensor",
            "unit": unit,
            "temperature": unit == "°C",
            "numeric": True,
        }
    if value in {"On", "Off"}:
        return {"component": "binary_sensor"}
    return {"component": "sensor", "numeric": False}  # enum / status text


def _descriptor(r: dict, classification: dict) -> dict:
    """A discovery row's full descriptor: its classification plus identity.

    The sweep emits descriptors from two places — a successful read and a
    fused-out datapoint — so the identity fields live here once and the two
    cannot drift apart.
    """
    return {
        **classification,
        "pid": r["pid"], "name": r["name"], "slug": slugify(r["caption"]),
        "tier": r["tier"], "node": r["node"], "path": r["path"],
    }


# The descriptor fields _descriptor adds; the rest is the classification.
_IDENTITY_FIELDS = {"pid", "name", "slug", "tier", "node", "path"}


def _classification(descriptor: dict) -> dict:
    """The classification a descriptor carries, without its identity."""
    return {k: v for k, v in descriptor.items() if k not in _IDENTITY_FIELDS}


# The OZW672-family activation-key slot. PlantItemIds are per controller family
# (the object dictionary is standardized), so the id transfers across plants of
# the same hardware; the caption rule is the plant-independent half.
SECRET_PID = 457
SECRET_CAPTION = "activation key"

# A failed sweep read is re-queued to the back at most this many times.
SWEEP_MAX_ATTEMPTS = 3


def is_secret(caption: str, pid: int) -> bool:
    """Whether a datapoint is a license secret that must never be read.

    Excluded before any read, so it can reach no value, state, history or
    diagnostics. Documented gap: a non-English plant's caption will not match
    the English blocklist; the id rule still catches the OZW672 family.
    """
    return SECRET_CAPTION in caption.lower() or pid == SECRET_PID


def _dedupe_rows(rows: list[dict], excluded_pids: set[int]) -> list[dict]:
    """Keep the first row per pid, excluding pids secret in any source."""
    seen = set()
    result = []
    for r in rows:
        if r["pid"] in excluded_pids or r["pid"] in seen:
            continue
        seen.add(r["pid"])
        result.append(r)
    return result


def _pid(raw) -> int:
    """PlantItemId as an int; the frames always carry a number."""
    return int(raw)


@dataclass
class SweepResult:
    """What one discovery sweep produced.

    empty: datapoints that read successfully but carry no value — the
    pre-disable candidates. failed: datapoints whose read never succeeded
    (fuse blown) — never pre-disabled; polling retries them. The two sets are
    disjoint: a datapoint is either read or failed.
    """

    descriptors: list[dict]
    empty: set[int] = field(default_factory=set)
    failed: set[int] = field(default_factory=set)


class Discovered(NamedTuple):
    """What a Setup's sweep hands to the entry load that follows it.

    The client the sweep logged in with travels along, so the entry's first
    refresh reuses that session instead of logging in and sweeping again; the
    sweep result carries the catalog and the empty/failed sets that drive the
    pre-disable and the retry queue. Composed rather than mirrored, so a
    field added to SweepResult cannot silently fail to travel.
    """

    client: ClimatixClient
    sweep: SweepResult


class ClimatixClient:
    """One plant's worth of Climatix access. Not thread-safe."""

    def __init__(
        self,
        user: str,
        passwd: str,
        totp_secret: str,
        plant_id: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ):
        self.user = user
        self.passwd = passwd
        self.totp_secret = totp_secret
        self.plant_id = plant_id
        self.s: aiohttp.ClientSession | None = session
        self.base: str | None = None
        self.sid: str | None = None
        # Whether login() has run on this session. The session itself outlives a
        # re-login, so it cannot double as the "are we authenticated" flag the
        # way a requests.Session being None used to.
        self._authed = False
        # Values sweep() has already read, awaiting the next read_values().
        self._discovered_values: dict[int, str | None] = {}

    # --- login -------------------------------------------------------------

    async def _get_text(self, url: str, **kw) -> str:
        """GET and return the body, raising on HTTP error."""
        async with self.s.get(url, **kw) as r:
            r.raise_for_status()
            return await r.text()

    async def _post_text(self, url: str, data: dict, **kw) -> str:
        """POST a form and return the body, raising on HTTP error."""
        async with self.s.post(url, data=data, **kw) as r:
            r.raise_for_status()
            return await r.text()

    def _cookie_names(self) -> set[str]:
        """Every cookie name currently in the jar, across all domains."""
        return {c.key for c in self.s.cookie_jar}

    @staticmethod
    def _settings(html: str):
        m = re.search(r"var SETTINGS = (\{.*?\});", html, re.DOTALL)
        return json.loads(m.group(1)) if m else None

    async def _selfasserted(self, st, body):
        t, p = st["hosts"]["tenant"], st["hosts"]["policy"]
        await self._post_text(
            f"{B2C}{t}/SelfAsserted?tx={st['transId']}&p={p}",
            data={"request_type": "RESPONSE", **body},
            headers={"X-CSRF-TOKEN": st["csrf"], "X-Requested-With": "XMLHttpRequest"},
        )

    async def _confirmed(self, st) -> str:
        t, p = st["hosts"]["tenant"], st["hosts"]["policy"]
        return await self._get_text(
            f"{B2C}{t}/api/{st['api']}/confirmed"
            f"?rememberMe=false&csrf_token={st['csrf']}&tx={st['transId']}&p={p}"
        )

    async def login(self) -> None:
        """Authenticate to the app (app cookie). Does not open a plant session.

        Raises AuthError for bad credentials/TOTP.
        """
        # A re-login must start from a clean jar, or the stale B2C and
        # application cookies short-circuit the handoff below. The session is
        # ours alone (see the module docstring), so clearing it is safe.
        self.s.cookie_jar.clear()
        if getattr(self.s.cookie_jar, "_quote_cookie", False):
            raise ClimatixError(
                "session must use aiohttp.CookieJar(quote_cookie=False); "
                "B2C rejects quoted cookies with a bare 400"
            )
        # warmup: ASP.NET_SessionId must exist before ExternalLogin, else the handoff is silently dropped
        await self._get_text(f"{WWW}/")
        st = self._settings(await self._get_text(EXTLOGIN))
        if not st:
            raise ClimatixError("no B2C SETTINGS (login page changed?)")
        await self._selfasserted(st, {"email": self.user, "password": self.passwd})
        st = self._settings(await self._confirmed(st))
        if not st:
            raise AuthError("credentials rejected")
        try:
            code = await totp(self.totp_secret)
        except Exception as e:  # bad base32 secret
            raise AuthError(f"invalid TOTP secret: {e}") from e
        await self._selfasserted(st, {"otpCode": code})
        html = await self._confirmed(st)
        idt = self._input_value(html, "id_token")
        if not idt:
            raise AuthError("TOTP rejected")
        await self._post_text(
            f"{WWW}/signin-climatixid",
            data={"id_token": idt, "state": self._input_value(html, "state")},
        )
        if ".AspNet.ApplicationCookie" not in self._cookie_names():
            raise ClimatixError("id_token exchange failed")

    @staticmethod
    def _input_value(html: str, name: str):
        m = re.search(name + r"['\"][^>]*\bvalue=['\"]([^'\"]+)", html)
        return m.group(1) if m else None

    # --- plants ------------------------------------------------------------

    async def list_plants(self) -> list[dict]:
        """Plants this account can access: [{'id', 'name'}]. Requires login()."""
        async with self.s.get(f"{WWW}/clx/users/me") as r:
            me = await r.json(content_type=None)
        tenant = me.get("preferredTenantId")
        ids = [pid for res in me.get("assignedResources", []) for pid in res.get("Plants", {})]
        plants = []
        for pid in ids:
            name = pid
            try:
                async with self.s.get(
                    f"{WWW}/clx/plants/{pid}?tenantId={tenant}&locale=en-US"
                ) as r:
                    d = await r.json(content_type=None)
                name = d.get("name") or pid
            except Exception as e:  # noqa: BLE001 - the name is cosmetic; fall back to the id
                LOGGER.debug("Could not fetch the name of plant %s: %r", pid, e)
            plants.append({"id": pid, "name": name})
        return plants

    # --- plant session -----------------------------------------------------

    async def _open_remoteweb(self) -> None:
        html = await self._get_text(
            f"{WWW}/Site/Site/LaunchWebAccess/{self.plant_id}/?inFrame=true&openEnergyIndicatorPage=false"
        )
        m = re.search(r"/Site/RemoteWeb/([0-9a-f-]{36})/web", html)
        remote = m.group(1) if m else DEFAULT_REMOTE
        fields = dict(re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', html))
        self.base = f"{WWW}/Site/RemoteWeb/{remote}/web"
        await self._post_text(self.base + "/", data=fields)  # proxySession
        await self._get_text(self.base + "/")
        await self._get_text(self.base + "/main.app")  # sets SessionId cookie
        # Filter at the RemoteWeb path, not the site root: this cookie is
        # scoped to /Site/RemoteWeb/<uuid>/web and aiohttp honours cookie
        # paths, so a root-level lookup never sees it.
        jar = self.s.cookie_jar.filter_cookies(yarl.URL(self.base + "/"))
        self.sid = jar["SessionId"].value if "SessionId" in jar else None
        if not self.sid:
            raise ClimatixError("no RemoteWeb SessionId")

    async def _ensure(self) -> None:
        if self.s is None:
            raise ClimatixError("no aiohttp session was given to the client")
        if not self._authed:
            await self.login()
            self._authed = True
        if self.base is None:
            await self._open_remoteweb()

    async def _relogin(self) -> None:
        """Force a clean re-login after a session expiry.

        The session cookie stays — login() clears its own cookie jar — but the
        authentication and plant state go, so the next _ensure() logs in and
        reopens the plant session.
        """
        self._authed = False
        self.base = self.sid = None
        await self._ensure()

    async def _ajax(self, service: str, **params):
        q = "".join(f"{k}={v}&" for k, v in params.items())
        async with self.s.get(
            f"{self.base}/ajax.app?SessionId={self.sid}&service={service}&{q}_={int(time.time() * 1000)}",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as r:
            if r.status == 401 or "application/json" not in r.headers.get("content-type", ""):
                raise SessionExpired(f"{service}: status {r.status}")
            return await r.json(content_type=None)

    async def _entry_page_id(self) -> str:
        html = await self._get_text(self.base + "/main.app")
        m = re.search(r'value="(\d+)"\s+id="plantItemId"', html)
        if not m:
            raise ClimatixError("could not find entry plantItemId in main.app")
        return m.group(1)

    async def get_dp(self, pid: int) -> tuple[str | None, str]:
        """(value, unit). value is a stripped string, or None when there is no reading."""
        d = await self._ajax("getDp", plantItemId=pid)
        v = d.get("value", "").strip()
        return (None if v in {"----", "---", ""} else v), d.get("unit", "")

    # --- high level --------------------------------------------------------

    async def _page_rows(self) -> list[dict]:
        """Raw overview rows; sweep() filters secrets and deduplicates globally."""
        data = await self._ajax("getDiagramPage", plantItemId=await self._entry_page_id())
        rows = []
        for e in data["DIE_Dp_Ary"]:
            dp = e["Dp_Obj"]
            raw = dp["PlantItemId"]
            if raw in {0, "0"}:
                continue  # separator entry
            pid = _pid(raw)
            caption = (e.get("DpTxt_Obj", {}).get("Txt") or e.get("DpTxt_Obj", {}).get("TxtShort") or f"dp{pid}").strip()
            rows.append({"pid": pid, "caption": caption, "path": None, "selector": None, "node": None})
        return rows

    async def _menu(self, node: int) -> dict:
        """One device-tree menu, re-logging in once on session expiry.

        Any other failure propagates: a failed tree walk fails the whole sweep,
        because nothing can be enumerated without it and a partial plant is
        worse than a clear error.
        """
        for attempt in range(2):
            try:
                return await self._ajax("getMenuAndDataPointList", plantItemId=node, view="diagram")
            except SessionExpired:
                if attempt:
                    raise ClimatixError(f"device tree walk failed at node {node}") from None
                await self._relogin()

    async def _tree_rows(self) -> list[dict]:
        """Raw device-tree rows; sweep() filters secrets and deduplicates globally.

        Walks the menus from the home node, skipping separator entries (pid 0,
        no caption). Secret filtering and first-sighting deduplication happen
        after the page and tree have both been read.
        """
        rows, visited = [], set()

        async def walk(node: int, path: str, node_info: dict | None) -> None:
            if node in visited:
                return
            visited.add(node)
            d = await self._menu(node)
            for e in d.get("DataPoints") or []:
                if not isinstance(e, dict):
                    continue
                raw = e.get("PlantItemId")
                if raw in {None, "", 0, "0"}:
                    continue  # separator entry
                pid = _pid(raw)
                caption = str(e.get("Txt") or e.get("TxtShort") or "").strip()
                rows.append({
                    "pid": pid,
                    "caption": caption or f"dp{pid}",
                    "path": path,
                    "selector": str(e.get("TxtForSelector") or "").strip() or None,
                    "node": node_info,
                })
            for m in d.get("Menues") or []:
                if isinstance(m, dict) and m.get("PlantItemId"):
                    cap = str(m.get("Txt") or "?").strip()
                    info = {"pid": _pid(m["PlantItemId"]), "name": cap}
                    # The first menu below Home is the controller; deeper menus
                    # inherit it, so a datapoint's node is always its
                    # controller, however deep the tree nests — entities group
                    # under controllers, not under leaf menus named "Local".
                    # Home-level datapoints (node_info None) stay on the hub.
                    await walk(info["pid"], f"{path} > {cap}", node_info or info)

        await walk(1, "Home", None)
        return rows

    async def sweep(
        self,
        on_progress: Callable[[int, int], None] | None = None,
        catalog: list[dict] | None = None,
    ) -> SweepResult:
        """Enumerate the whole plant and read every datapoint once.

        The device tree and the overview page are unioned, deduplicated by
        datapoint id: a datapoint on both keeps its tree context (controller,
        path) but gets the overview tier, because it is on the overview page.
        Blocklisted datapoints are dropped before any read.

        The sample value read for classification is remembered, so the first
        read_values() reuses it instead of fetching everything again. Failed
        reads are re-queued to the back of the queue, at most
        SWEEP_MAX_ATTEMPTS per datapoint; session expiry is recovered by
        re-login and does not consume an attempt (a failed re-login does).
        Datapoints still failing after the fuse land in `failed` — never in
        `empty`, so a network blip cannot retire a live datapoint.

        `catalog` is the catalog a resync replaces, none on an initial Setup.
        A datapoint that fuses out has no sample to classify from, so it keeps
        the classification its catalog entry has; only one the catalog does
        not know falls back to a text sensor. Without that a read failure
        would move a binary sensor to the sensor platform and leave its
        entity unbacked. A successful read always classifies from what it
        read.

        `on_progress(done, total)` tracks resolved datapoints (read or fused
        out): once with done=0 when enumeration finishes, then after every
        resolution. Setup blocks on this sweep, so the callback is what keeps
        a large plant from looking like a hang.
        """
        await self._ensure()
        self._discovered_values = {}
        page = await self._page_rows()
        tree = await self._tree_rows()
        secret_pids = {
            r["pid"] for r in page if is_secret(r["caption"], r["pid"])
        }
        secret_pids.update(
            r["pid"] for r in tree if is_secret(r["caption"], r["pid"])
        )
        page = _dedupe_rows(page, secret_pids)
        tree = _dedupe_rows(tree, secret_pids)

        tree_by_pid = {r["pid"]: r for r in tree}
        rows = [{**(tree_by_pid.get(r["pid"]) or r), "tier": "overview"} for r in page]
        in_rows = {r["pid"] for r in rows}
        rows += [{**r, "tier": "tree"} for r in tree if r["pid"] not in in_rows]
        assign_names(rows)

        # Overview first: the fast tier's values land before the slow tier's.
        queue = [r for r in rows if r["tier"] == "overview"]
        queue += [r for r in rows if r["tier"] == "tree"]

        catalogued = {d["pid"]: _classification(d) for d in catalog or []}
        descriptors: list[dict] = []
        empty: set[int] = set()
        failed: set[int] = set()
        attempts: dict[int, int] = {}
        total, done = len(queue), 0
        if on_progress is not None:
            on_progress(0, total)
        while queue:
            r = queue.pop(0)
            pid = r["pid"]
            value, unit, ok = None, "", False
            # What ended this attempt, kept so a failure is logged with its
            # cause instead of only counted.
            error: Exception | None = None
            recoveries = 0
            while not ok and error is None:
                try:
                    value, unit = await self.get_dp(pid)
                    ok = True
                except SessionExpired as expired:
                    # Re-login recovers the session without spending an
                    # attempt; a datapoint that keeps expiring is counted as
                    # failing rather than looped on forever.
                    recoveries += 1
                    if recoveries > 2:
                        error = expired
                        continue
                    try:
                        await self._relogin()
                    except Exception as e:  # noqa: BLE001 - counted and logged below
                        error = e
                except Exception as e:  # noqa: BLE001 - counted and logged below
                    error = e
            if error is not None:
                attempts[pid] = attempts.get(pid, 0) + 1
            if ok:
                self._discovered_values[pid] = value
                done += 1
                if on_progress is not None:
                    on_progress(done, total)
                descriptors.append(_descriptor(r, describe(r["caption"], value, unit)))
                if value is None:
                    empty.add(pid)
            elif attempts[pid] >= SWEEP_MAX_ATTEMPTS:
                LOGGER.warning(
                    "Datapoint %s failed to read %d times; polling will retry "
                    "it. Last error: %r",
                    pid, attempts[pid], error,
                )
                failed.add(pid)
                # The datapoint stays visible: an enabled, unknown entity that
                # polling retries (the tree tier's jump queue), never a missing
                # entity — a network blip must not retire a live datapoint. Its
                # classification is the catalog's, or for a datapoint the
                # catalog does not know the unknown-data default: a text sensor.
                unknown = describe(r["caption"], None, "")
                descriptors.append(_descriptor(r, catalogued.get(pid, unknown)))
                done += 1
                if on_progress is not None:
                    on_progress(done, total)
            else:
                LOGGER.debug(
                    "Datapoint %s failed to read (attempt %d of %d), re-queued: %r",
                    pid, attempts[pid], SWEEP_MAX_ATTEMPTS, error,
                )
                queue.append(r)  # re-queue to the back; the fuse is per pid
        return SweepResult(descriptors, empty, failed)

    async def read_values(
        self, descriptors: list[dict], *, fetch_pids: set[int] | None = None
    ) -> dict[int, str | None]:
        """Read descriptor values, re-logging in once on session expiry.

        Values the last sweep() already read are reused rather than fetched
        again; the cache is consumed here, so every later poll reads fresh.
        `fetch_pids` limits new network reads; cached values are always reused.
        None means every uncached descriptor may be fetched. A datapoint whose
        read fails for a reason other than session expiry is left out of the
        result: the coordinator merges into its data, so the entity keeps its
        last known value — stale beats unknown.
        """
        cached = self._discovered_values
        self._discovered_values = {}
        for _ in range(2):
            try:
                await self._ensure()
                out = {}
                for d in descriptors:
                    pid = d["pid"]
                    if pid in cached:
                        out[pid] = cached[pid]
                    elif fetch_pids is None or pid in fetch_pids:
                        try:
                            out[pid] = (await self.get_dp(pid))[0]
                        except SessionExpired:
                            raise
                        except Exception as e:  # noqa: BLE001 - per-datapoint tolerance; see docstring
                            # Debug, not warning: a dead datapoint would
                            # otherwise warn on every poll.
                            LOGGER.debug("Datapoint %s failed to read: %r", pid, e)
                return out
            except SessionExpired:
                await self._relogin()
        raise SessionExpired("re-login did not recover session")
