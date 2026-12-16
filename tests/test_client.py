"""Offline tests for the Climatix IC client and its HA-free selection logic.

`client.py` imports no Home Assistant by design, so everything below runs with
`aiohttp` as the only dependency and never touches the network::

    python3 tests/test_client.py

The TOTP is the piece worth pinning hardest. A wrong code is indistinguishable
from a wrong password from the outside — the tenant just refuses the login —
and the replay guard exists because Climatix rejects a code reused within its
window, which happens naturally when the config flow validates and the
coordinator then logs in seconds later.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "climatix_ic"
_pkg = types.ModuleType("cx")
_pkg.__path__ = [str(_PKG)]  # type: ignore[attr-defined]
sys.modules["cx"] = _pkg

_spec = importlib.util.spec_from_file_location("cx.client", _PKG / "client.py")
client = importlib.util.module_from_spec(_spec)
sys.modules["cx.client"] = client
_spec.loader.exec_module(client)

# const.py is HA-free as well (stdlib only), so the poll-selection logic that
# keeps disabled entities from being polled can be exercised here too.
_spec_const = importlib.util.spec_from_file_location("cx.const", _PKG / "const.py")
const = importlib.util.module_from_spec(_spec_const)
sys.modules["cx.const"] = const
_spec_const.loader.exec_module(const)


# --- TOTP -----------------------------------------------------------------

# RFC 6238 appendix B, SHA-1 rows. The secret is the ASCII string
# "12345678901234567890"; the RFC prints 8-digit codes, so a 6-digit
# implementation must produce their last six digits.
_RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
_RFC_VECTORS = [
    (59, "287082"),
    (1111111109, "081804"),
    (1111111111, "050471"),
    (1234567890, "005924"),
    (2000000000, "279037"),
    (20000000000, "353130"),
]


async def _noop_sleep(_seconds):
    """Stand-in for asyncio.sleep so a frozen clock does not stall the test."""


def _totp_at(secret: str, now: float) -> str:
    """Run totp() with the clock frozen at ``now`` and sleeping disabled."""
    real_time, real_sleep = client.time.time, client.asyncio.sleep
    client.time.time = lambda: now
    client.asyncio.sleep = _noop_sleep
    client._last_totp_counter = None
    try:
        return asyncio.run(client.totp(secret))
    finally:
        client.time.time, client.asyncio.sleep = real_time, real_sleep


def test_totp_matches_the_rfc_6238_vectors():
    """Pinned against the standard, not against our own output."""
    for now, expected in _RFC_VECTORS:
        got = _totp_at(_RFC_SECRET, now)
        assert got == expected, f"t={now}: {got} != {expected}"
        assert len(got) == 6 and got.isdigit()


def test_totp_accepts_lowercase_and_mixed_case_secrets():
    """Casing is not part of the secret's value (issue #3).

    Climatix's MFA setup screen shows the key in lowercase; base32 is
    canonically uppercase, and a lowercase paste used to fail decoding —
    which surfaced as the generic "invalid email, password or TOTP secret".
    """
    lowered = _RFC_SECRET.lower()
    mixed = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(_RFC_SECRET))
    for now, expected in _RFC_VECTORS:
        assert _totp_at(lowered, now) == expected, f"t={now}: lowercase"
        assert _totp_at(mixed, now) == expected, f"t={now}: mixed case"


def test_totp_accepts_spaced_hyphenated_and_padded_secrets():
    """Separators and pasted padding are formatting, not part of the value.

    The secret gets copied out of QR tools, emails and the Climatix screen,
    where it often arrives with spaces, dashes or trailing "=" padding.
    """
    spaced = " ".join(_RFC_SECRET[i : i + 4] for i in range(0, len(_RFC_SECRET), 4))
    hyphenated = "-".join(_RFC_SECRET[i : i + 4] for i in range(0, len(_RFC_SECRET), 4))
    messy = spaced.lower().replace(" ", "-", 3) + "===="
    for now, expected in _RFC_VECTORS:
        assert _totp_at(spaced, now) == expected, f"t={now}: spaced"
        assert _totp_at(hyphenated, now) == expected, f"t={now}: hyphenated"
        assert _totp_at(messy, now) == expected, f"t={now}: messy"

    # 13 chars is not a multiple of 8, so decoding needs padding; every
    # rendering must converge on the same code, padded or not.
    short = "JBSWY3DPEHPK3"
    assert _totp_at(short, 59.0) == _totp_at(short + "===", 59.0)
    assert _totp_at(short, 59.0) == _totp_at(short.lower().replace("P", "p", 1), 59.0)


def test_totp_pads_short_codes_to_six_digits():
    """The truncation can produce a value below 100000; it must not be shortened.

    A five-character code is rejected outright, and it only happens for roughly
    one window in ten, so it will not show up in casual testing.
    """
    for base in range(0, 200000, 7):
        code = _totp_at(_RFC_SECRET, base * 30.0)
        assert len(code) == 6, f"t={base * 30}: {code!r}"


def test_totp_never_reuses_a_window():
    """A code already used in this process must not be handed out again.

    Climatix treats it as a replay. Two logins seconds apart is the normal
    case: the config flow validates credentials, then the coordinator's first
    refresh logs in again.
    """
    slept = []
    real_time, real_sleep = client.time.time, client.asyncio.sleep
    now = [1000.0]
    client.time.time = lambda: now[0]

    async def fake_sleep(s):
        slept.append(s)
        now[0] += s  # honour the sleep, as the real clock would

    client.asyncio.sleep = fake_sleep
    client._last_totp_counter = None
    try:
        first = asyncio.run(client.totp(_RFC_SECRET))
        first_counter = client._last_totp_counter
        second = asyncio.run(client.totp(_RFC_SECRET))
        second_counter = client._last_totp_counter
    finally:
        client.time.time, client.asyncio.sleep = real_time, real_sleep

    assert slept, "did not wait for a fresh window"
    assert second_counter == first_counter + 1, (first_counter, second_counter)
    assert first != second


def test_totp_avoids_the_tail_of_a_window():
    """A code generated at t+28 could expire mid-login, so wait it out."""
    real_time, real_sleep = client.time.time, client.asyncio.sleep
    # Windows are aligned to the epoch, so "28s in" means now % 30 == 28.
    now = [1048.0]
    assert now[0] % 30 == 28, "fixture is not in the tail of a window"
    client.time.time = lambda: now[0]
    slept = []

    async def fake_sleep(s):
        slept.append(s)
        now[0] += s

    client.asyncio.sleep = fake_sleep
    client._last_totp_counter = None
    try:
        asyncio.run(client.totp(_RFC_SECRET))
    finally:
        client.time.time, client.asyncio.sleep = real_time, real_sleep
    assert slept, "used a code from the last two seconds of a window"


# --- session shape --------------------------------------------------------


def test_session_for_disables_cookie_quoting():
    """aiohttp quotes cookie values; Azure B2C cannot read them if it does.

    Its encrypted `x-ms-cpim-*` cookies are full of `+`, `/` and `=`, which
    aiohttp wraps in double quotes. B2C then fails to decrypt its own cookie and
    answers the login POST with a bare `400 Bad Request` and no explanation —
    the single hardest failure in this client to diagnose, and the only reason
    the old `requests` version worked is that it never quoted them.
    """
    async def check():
        # A CookieJar binds to the running loop, so it must be built inside one.
        session = client.session_for()
        try:
            return session.cookie_jar._quote_cookie
        finally:
            await session.close()

    assert asyncio.run(check()) is False


def test_login_refuses_a_quoting_session():
    """Fail loudly at login rather than with an unexplained 400 later."""
    import aiohttp

    async def attempt():
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(quote_cookie=True)
        ) as session:
            c = client.ClimatixClient("u", "p", _RFC_SECRET, session=session)
            await c.login()

    try:
        asyncio.run(attempt())
    except client.ClimatixError as err:
        assert "quote_cookie" in str(err), err
    else:
        raise AssertionError("a quoting cookie jar was accepted")


# --- descriptor mapping ---------------------------------------------------


def test_describe_routes_by_unit_then_by_value():
    """A unit means numeric sensor; On/Off with no unit means binary_sensor."""
    temp = client.describe("Outside temp", "12.5", "°C")
    assert temp == {
        "component": "sensor",
        "unit": "°C",
        "temperature": True,
        "numeric": True,
    }

    pct = client.describe("Valve", "40", "%")
    assert pct["component"] == "sensor"
    assert pct["numeric"] is True
    assert pct["temperature"] is False

    for state in ("On", "Off"):
        assert client.describe("Pump", state, "") == {"component": "binary_sensor"}

    text = client.describe("Mode", "Comfort", "")
    assert text == {"component": "sensor", "numeric": False}


def test_describe_prefers_the_unit_over_an_onoff_value():
    """A datapoint carrying a unit is numeric even if it currently reads "On".

    Unit-bearing datapoints are numeric by definition; classifying one as a
    binary_sensor because of a transient sample would strip its unit and its
    history.
    """
    d = client.describe("Something", "On", "%")
    assert d["component"] == "sensor"
    assert d["numeric"] is True


def test_slugify_is_safe_for_entity_ids():
    """Captions are free text from the controller and end up in entity_ids."""
    assert client.slugify("Boiler temp setpoint") == "boiler_temp_setpoint"
    assert client.slugify("Výstup °C / 2") == "v_stup_c_2"
    assert client.slugify("---") == ""
    assert client.slugify("  Trailing  ") == "trailing"
    assert not client.slugify("A B").startswith("_")
    assert not client.slugify("A B").endswith("_")


# --- HTML scraping --------------------------------------------------------


def test_settings_block_is_extracted_from_the_login_page():
    """Azure B2C hides the CSRF token and hostnames in an inline JS object."""
    html = """<html><script>
        var SETTINGS = {"transId":"abc","csrf":"tok","hosts":{"tenant":"/t","policy":"p"}};
        var OTHER = 1;
    </script></html>"""
    st = client.ClimatixClient._settings(html)
    assert st["csrf"] == "tok"
    assert st["hosts"]["tenant"] == "/t"
    assert client.ClimatixClient._settings("<html>no settings</html>") is None


def test_input_value_extraction():
    """The confirmed-page form fields are read straight out of the markup."""
    html = '<input type="hidden" name="state" value="xyz123" /><input name="other" value="q">'
    assert client.ClimatixClient._input_value(html, "state") == "xyz123"
    assert client.ClimatixClient._input_value(html, "missing") is None


# --- datapoint reads ------------------------------------------------------


def _client_with(ajax):
    c = client.ClimatixClient("u", "p", _RFC_SECRET, plant_id="plant")

    async def _async_ajax(service, **params):
        return ajax(service, **params)

    async def _noop_ensure():
        return None

    c._ajax = _async_ajax
    c._ensure = _noop_ensure
    return c


def test_no_reading_sentinels_become_none():
    """The controller prints dashes for a datapoint it has no value for.

    Passed through as a string they would land in HA as the literal "----",
    which for a numeric sensor is an unparseable state rather than "unknown".
    """
    for blank in ("----", "---", "", "  "):
        c = _client_with(lambda service, **kw: {"value": blank, "unit": ""})
        assert asyncio.run(c.get_dp(1)) == (None, ""), blank
    c = _client_with(lambda service, **kw: {"value": " 21.5 ", "unit": "°C"})
    assert asyncio.run(c.get_dp(1)) == ("21.5", "°C")


def test_discover_dedupes_by_id_and_disambiguates_repeated_captions():
    """Captions repeat across a plant; entity names must still be distinct.

    The same datapoint can also appear twice on the overview diagram, which
    would otherwise create two entities fighting over one unique_id.
    """
    page = {
        "DIE_Dp_Ary": [
            {"Dp_Obj": {"PlantItemId": 11}, "DpTxt_Obj": {"Txt": "Temp"}},
            {"Dp_Obj": {"PlantItemId": 12}, "DpTxt_Obj": {"Txt": "Temp"}},
            {"Dp_Obj": {"PlantItemId": 11}, "DpTxt_Obj": {"Txt": "Temp"}},  # duplicate
            {"Dp_Obj": {"PlantItemId": 13}, "DpTxt_Obj": {"Txt": "Unique"}},
            {"Dp_Obj": {"PlantItemId": 14}, "DpTxt_Obj": {}},  # no caption at all
        ]
    }

    def ajax(service, **params):
        if service == "getDiagramPage":
            return page
        return {"value": "1", "unit": "°C"}

    c = _client_with(ajax)
    async def _entry():
        return "1"

    c._entry_page_id = _entry
    out = asyncio.run(c.discover())

    assert [d["pid"] for d in out] == [11, 12, 13, 14], "duplicate pid not dropped"
    names = {d["pid"]: d["name"] for d in out}
    assert names[11] == "Temp (11)"
    assert names[12] == "Temp (12)"
    assert names[13] == "Unique", "a unique caption must not be decorated"
    assert names[14] == "dp14", "missing caption should fall back to the id"
    assert all(d["slug"] == client.slugify(d["name"].split(" (")[0]) for d in out)


def test_read_values_relogs_in_once_then_gives_up():
    """A stale session must be recovered from exactly once, not looped on."""
    calls = []

    def ajax(service, **params):
        calls.append(service)
        raise client.SessionExpired("stale")

    c = _client_with(ajax)
    try:
        asyncio.run(c.read_values([{"pid": 1}]))
    except client.SessionExpired:
        pass
    else:
        raise AssertionError("a permanently stale session was reported as success")
    assert len(calls) == 2, f"expected one retry, got {len(calls)} attempts"


def test_read_values_recovers_when_the_retry_succeeds():
    """The common case: the session went stale, a re-login fixes it."""
    state = {"fail": True}

    def ajax(service, **params):
        if state["fail"]:
            state["fail"] = False
            raise client.SessionExpired("stale")
        return {"value": "42", "unit": "°C"}

    c = _client_with(ajax)
    assert asyncio.run(c.read_values([{"pid": 7}])) == {7: "42"}


def _overview_client(pids, fetched):
    """A client whose overview page holds ``pids``; every getDp appends to ``fetched``."""
    page = {
        "DIE_Dp_Ary": [
            {"Dp_Obj": {"PlantItemId": p}, "DpTxt_Obj": {"Txt": f"Cap {p}"}} for p in pids
        ]
    }

    def ajax(service, **params):
        if service == "getDiagramPage":
            return page
        fetched.append(params["plantItemId"])
        return {"value": "21.5", "unit": "°C"}

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    return c


def test_first_poll_reuses_the_values_discover_already_read():
    """discover() reads each value once to classify it; the first read_values()
    must reuse those readings instead of fetching the whole page a second time."""
    fetched = []
    c = _overview_client([11, 12], fetched)
    descs = asyncio.run(c.discover())
    assert fetched == [11, 12], "discover() should read each overview datapoint once"
    assert asyncio.run(c.read_values(descs)) == {11: "21.5", 12: "21.5"}
    assert fetched == [11, 12], "the first poll must not re-read what discover() already read"


def test_later_polls_read_everything_fresh():
    """The discovery cache is consumed by the first read_values(); the next
    poll must hit the wire again."""
    fetched = []
    c = _overview_client([11, 12], fetched)
    descs = asyncio.run(c.discover())
    assert asyncio.run(c.read_values(descs)) == {11: "21.5", 12: "21.5"}
    assert asyncio.run(c.read_values(descs)) == {11: "21.5", 12: "21.5"}
    assert fetched == [11, 12, 11, 12], "the second poll must re-read from the plant"


def test_discover_reports_progress():
    """Setup blocks on discover()'s read sweep; the progress callback is what
    makes a large plant observable instead of a silent hang."""
    fetched = []
    c = _overview_client([11, 12], fetched)
    events = []
    asyncio.run(c.discover(on_progress=lambda done, total: events.append((done, total))))
    assert events == [(0, 2), (1, 2), (2, 2)]


# --- selection (const.py: which datapoints to poll) ------------------------

def _reg(unique_id, config_entry_id, disabled_by):
    return types.SimpleNamespace(
        unique_id=unique_id, config_entry_id=config_entry_id, disabled_by=disabled_by
    )


def test_datapoint_uid_is_the_shared_format():
    """The unique_id format is '<entry_id>_<pid>'; pinned so entity creation
    and the poll filter (both via datapoint_uid) cannot drift apart."""
    assert const.datapoint_uid("e1", 42) == "e1_42"
    assert const.datapoint_uid("e1", "42") == "e1_42"


def test_no_registry_entries_polls_everything():
    d = [{"pid": 1}, {"pid": 2}]
    assert const.active_descriptors(d, "e1", []) == d


def test_disabled_datapoint_of_this_entry_is_skipped():
    d = [{"pid": 1}, {"pid": 2}, {"pid": 3}]
    regs = [_reg("e1_2", "e1", object())]  # any truthy disabled_by counts
    assert const.active_descriptors(d, "e1", regs) == [{"pid": 1}, {"pid": 3}]


def test_disabled_by_any_reason_is_skipped():
    """user, integration, device, area, config-entry: all truthy, all skipped."""
    d = [{"pid": 1}, {"pid": 2}]
    regs = [_reg("e1_1", "e1", "DisabledByUser"), _reg("e1_2", "e1", "DisabledByDevice")]
    assert const.active_descriptors(d, "e1", regs) == []


def test_other_config_entries_are_ignored():
    """A disabled entity from another config entry must not filter this entry's
    datapoints — even when its unique_id would collide with one of ours."""
    d = [{"pid": 1}, {"pid": 2}]
    regs = [_reg("e1_1", "OTHER", "user")]  # uid matches our pid 1, entry differs
    assert const.active_descriptors(d, "e1", regs) == d


def test_datapoint_missing_from_registry_is_kept():
    """Only explicitly-disabled entities are skipped; a datapoint with no
    registry entry (new since the last setup) is still polled."""
    d = [{"pid": 1}, {"pid": 2}]
    regs = [_reg("e1_1", "e1", "user")]
    assert const.active_descriptors(d, "e1", regs) == [{"pid": 2}]


def test_enabled_datapoint_with_none_disabled_by_is_kept():
    d = [{"pid": 1}, {"pid": 2}]
    regs = [_reg("e1_1", "e1", None), _reg("e1_2", "e1", "user")]
    assert const.active_descriptors(d, "e1", regs) == [{"pid": 1}]


def _main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
