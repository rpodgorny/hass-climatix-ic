"""Headless Climatix IC client (async).

No browser: Azure B2C login + TOTP over aiohttp, then reads datapoints from the
RemoteWeb `getDp` JSON endpoint. Nothing here imports Home Assistant, so it can be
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

import base64
import hashlib
import hmac
import json
import re
import asyncio
import struct
import time
from collections.abc import Callable

import aiohttp
import yarl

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
    if value in ("On", "Off"):
        return {"component": "binary_sensor"}
    return {"component": "sensor", "numeric": False}  # enum / status text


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
        # Values discover() has already read, awaiting the next read_values().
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
        m = re.search(r"var SETTINGS = (\{.*?\});", html, re.S)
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
            except Exception:  # name is cosmetic; fall back to id
                pass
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
        return (None if v in ("----", "---", "") else v), d.get("unit", "")

    # --- high level --------------------------------------------------------

    async def discover(self, on_progress: Callable[[int, int], None] | None = None) -> list[dict]:
        """Enumerate the plant's overview datapoints as HA entity descriptors.

        [{'pid', 'name', 'slug', 'component', 'unit'?, 'temperature'?, 'numeric'?}]

        The sample value read for classification is remembered, so the next
        read_values() reuses it instead of fetching every datapoint again —
        without this the first poll reads the whole overview page twice.

        `on_progress(done, total)` tracks the read sweep: once with done=0 when
        the datapoints are detected, then after every read with how many are
        done. Setup blocks on this sweep, so the callback is what keeps a large
        plant from looking like a hang.
        """
        await self._ensure()
        self._discovered_values = {}
        data = await self._ajax("getDiagramPage", plantItemId=await self._entry_page_id())
        rows, seen = [], set()
        for e in data["DIE_Dp_Ary"]:
            dp = e["Dp_Obj"]
            pid = dp["PlantItemId"]
            if pid in seen:
                continue
            seen.add(pid)
            caption = (e.get("DpTxt_Obj", {}).get("Txt") or e.get("DpTxt_Obj", {}).get("TxtShort") or f"dp{pid}").strip()
            rows.append((pid, caption))
        captions = [c for _, c in rows]
        out = []
        total = len(rows)
        if on_progress is not None:
            on_progress(0, total)
        for i, (pid, caption) in enumerate(rows, 1):
            value, unit = await self.get_dp(pid)
            if on_progress is not None:
                on_progress(i, total)
            self._discovered_values[pid] = value
            desc = describe(caption, value, unit)
            # captions are not unique across the plant; disambiguate the display name with the id
            desc["pid"] = pid
            desc["name"] = f"{caption} ({pid})" if captions.count(caption) > 1 else caption
            desc["slug"] = slugify(caption)  # entity_id uses this + pid, never the plant name
            out.append(desc)
        return out

    async def read_values(self, descriptors: list[dict]) -> dict[int, str | None]:
        """Read every descriptor's value, re-logging in once on session expiry.

        Values the last discover() already read are reused rather than fetched
        again; the cache is consumed here, so every later poll reads fresh.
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
                    else:
                        out[pid] = (await self.get_dp(pid))[0]
                return out
            except SessionExpired:
                # Force a clean re-login. The session stays — login() clears its
                # cookie jar — but the authentication and plant state go.
                self._authed = False
                self.base = self.sid = None
        raise SessionExpired("re-login did not recover session")
