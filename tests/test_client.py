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
import contextlib
import importlib.util
import logging
import sys
import types
from pathlib import Path

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "climatix_ic"
_pkg = types.ModuleType("cx")
_pkg.__path__ = [str(_PKG)]  # type: ignore[attr-defined]
sys.modules["cx"] = _pkg

# const.py is HA-free as well (stdlib only), and client.py imports its pure
# helpers from it — load it first so both names share one module instance.
_spec_const = importlib.util.spec_from_file_location("cx.const", _PKG / "const.py")
const = importlib.util.module_from_spec(_spec_const)
sys.modules["cx.const"] = const
_spec_const.loader.exec_module(const)

_spec = importlib.util.spec_from_file_location("cx.client", _PKG / "client.py")
client = importlib.util.module_from_spec(_spec)
sys.modules["cx.client"] = client
_spec.loader.exec_module(client)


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

    for state in ["On", "Off"]:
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
    for blank in ["----", "---", "", "  "]:
        c = _client_with(lambda service, _blank=blank, **kw: {"value": _blank, "unit": ""})
        assert asyncio.run(c.get_dp(1)) == (None, ""), blank
    c = _client_with(lambda service, **kw: {"value": " 21.5 ", "unit": "°C"})
    assert asyncio.run(c.get_dp(1)) == ("21.5", "°C")


def test_read_values_skips_datapoints_whose_read_fails():
    """Stale beats unknown: a failed read is left out of the result, so the
    coordinator's merge keeps the entity's last value instead of blanking it."""
    def ajax(service, **params):
        if params["plantItemId"] == 1:
            raise RuntimeError("blip")
        return {"value": "5", "unit": ""}

    c = _client_with(ajax)
    values = asyncio.run(c.read_values([{"pid": 1}, {"pid": 2}]))
    assert values == {2: "5"}, "the failed datapoint must be omitted, not None"


def test_read_values_filters_network_reads_but_keeps_cached_values():
    """Handover reuses every cached value but fetches only allowed pids."""
    tree = {"1": _tree_frame(dps=[
        {"PlantItemId": 1, "Txt": "One"},
        {"PlantItemId": 2, "Txt": "Two"},
        {"PlantItemId": 3, "Txt": "Three"},
        {"PlantItemId": 4, "Txt": "Four"},
    ])}
    reads = {
        1: ("cached-1", ""),
        2: ("", ""),
        3: RuntimeError("down"),
        4: RuntimeError("down"),
    }
    fetched = []
    c = _plant_client([], tree, reads, fetched)
    result = asyncio.run(c.sweep())
    reads[3] = ("value-3", "")
    fetched.clear()
    values = asyncio.run(c.read_values(
        result.descriptors, fetch_pids={3}
    ))
    assert values == {1: "cached-1", 2: None, 3: "value-3"}
    assert fetched == [3], "uncached pid 4 must not be fetched"


@contextlib.contextmanager
def _logged():
    """The integration's log records emitted inside the block, any level."""
    records = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append
    level = const.LOGGER.level
    const.LOGGER.addHandler(handler)
    const.LOGGER.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        const.LOGGER.removeHandler(handler)
        const.LOGGER.setLevel(level)


def test_read_values_logs_why_a_datapoint_read_failed():
    """A skipped read is tolerated, not hidden: the log names the datapoint
    and the cause, at debug so a dead datapoint does not warn on every poll."""
    def ajax(service, **params):
        if params["plantItemId"] == 1:
            raise RuntimeError("blip")
        return {"value": "5", "unit": ""}

    c = _client_with(ajax)
    with _logged() as records:
        asyncio.run(c.read_values([{"pid": 1}, {"pid": 2}]))
    assert [(r.levelno, r.args[0]) for r in records] == [(logging.DEBUG, 1)]
    assert "blip" in records[0].getMessage()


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


# --- discovery: the whole plant ---------------------------------------------

def _tree_frame(menues=None, dps=None):
    return {"Menues": menues or [], "DataPoints": dps or []}


def _plant_client(page_dps, tree, reads, fetched):
    """A client whose fake plant serves an overview page and a device tree.

    page_dps: [(pid, caption)] on the overview page.
    tree: {node_id: frame} served by getMenuAndDataPointList; a frame is
        {"Menues": [{"PlantItemId", "Txt"}],
         "DataPoints": [{"PlantItemId", "Txt", "TxtForSelector"}]}.
    reads: {pid: (value, unit)}; an entry holding an exception makes that
        getDp raise it. Every getDp appends its pid to ``fetched``.
    """
    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": [
                {"Dp_Obj": {"PlantItemId": p}, "DpTxt_Obj": {"Txt": c}}
                for p, c in page_dps
            ]}
        if service == "getMenuAndDataPointList":
            return tree[str(params["plantItemId"])]
        pid = params["plantItemId"]
        fetched.append(pid)
        r = reads[pid]
        if isinstance(r, BaseException):
            raise r
        return {"value": r[0], "unit": r[1]}

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    return c


def test_sweep_unions_page_and_tree_deduping_by_id():
    """The union keeps every datapoint once; one on both the page and the
    tree keeps its tree context (controller, path) but gets the overview
    tier, because it is on the overview page."""
    tree = {
        "1": _tree_frame(menues=[{"PlantItemId": 10, "Txt": "0.1 Controller"}]),
        "10": _tree_frame(dps=[
            {"PlantItemId": 12, "Txt": "Temp", "TxtForSelector": "Temp"},
            {"PlantItemId": 13, "Txt": "Boiler temp"},
        ]),
    }
    reads = {11: ("1.0", "°C"), 12: ("2.0", "°C"), 13: ("3.0", "°C")}
    fetched = []
    c = _plant_client([(11, "Temp"), (12, "Temp")], tree, reads, fetched)
    result = asyncio.run(c.sweep())

    by_pid = {d["pid"]: d for d in result.descriptors}
    assert set(by_pid) == {11, 12, 13}
    assert by_pid[12]["node"] == {"pid": 10, "name": "0.1 Controller"}
    assert by_pid[12]["path"] == "Home > 0.1 Controller"
    assert by_pid[12]["tier"] == "overview"
    assert by_pid[11]["node"] is None and by_pid[11]["tier"] == "overview"
    assert by_pid[13]["tier"] == "tree"
    assert sorted(fetched) == [11, 12, 13]


def test_sweep_nodes_every_datapoint_at_its_controller():
    """node is the top-level controller, however deep the tree nests: entities
    group under controllers, not under leaf menus named "Local" or "System"."""
    tree = {
        "1": _tree_frame(menues=[{"PlantItemId": 10, "Txt": "0.1 Controller"}]),
        "10": _tree_frame(menues=[{"PlantItemId": 20, "Txt": "Faults current"}]),
        "20": _tree_frame(menues=[{"PlantItemId": 30, "Txt": "Local"}]),
        "30": _tree_frame(dps=[{"PlantItemId": 14, "Txt": "Fault text"}]),
    }
    fetched = []
    c = _plant_client([], tree, {14: ("ok", "")}, fetched)
    result = asyncio.run(c.sweep())
    desc = result.descriptors[0]
    assert desc["node"] == {"pid": 10, "name": "0.1 Controller"}
    assert desc["path"] == "Home > 0.1 Controller > Faults current > Local"


def test_sweep_skips_separators_and_secrets():
    """pid-0 entries are separators, not datapoints; the activation key is
    dropped before any read, by caption and by id."""
    tree = {
        "1": _tree_frame(dps=[
            {"PlantItemId": 0, "Txt": ""},                      # separator
            {"PlantItemId": 457, "Txt": "Some other caption"},   # secret by id
            {"PlantItemId": 999, "Txt": "OZW activation key"},   # secret by caption
            {"PlantItemId": 14, "Txt": "Fault text"},
        ]),
    }
    fetched = []
    c = _plant_client([], tree, {14: ("ok", "")}, fetched)
    result = asyncio.run(c.sweep())
    assert [d["pid"] for d in result.descriptors] == [14]
    assert fetched == [14], "separators and secrets must never be read"


def test_sweep_skips_zero_pid_page_rows():
    """pid-0 placeholders on the overview page are separators, not reads."""
    tree = {"1": _tree_frame(dps=[])}
    fetched = []
    c = _plant_client(
        [(0, "Datapoint not available"), (0, "Datapoint not available"), (14, "Fault text")],
        tree,
        {0: ("placeholder", ""), 14: ("ok", "")},
        fetched,
    )
    result = asyncio.run(c.sweep())
    assert [d["pid"] for d in result.descriptors] == [14]
    assert fetched == [14], "zero-pid page placeholders must never be read"


def test_sweep_secret_pid_wins_across_page_and_tree():
    """A secret occurrence anywhere suppresses that pid in both sources."""
    tree = {
        "1": _tree_frame(dps=[
            {"PlantItemId": 42, "Txt": "OZW activation key"},
            {"PlantItemId": 457, "Txt": "Some other caption"},
        ]),
    }
    fetched = []
    c = _plant_client(
        [(42, "Temp"), (457, "Temp")],
        tree,
        {42: ("should not be read", ""), 457: ("should not be read", "")},
        fetched,
    )
    result = asyncio.run(c.sweep())
    assert result.descriptors == []
    assert fetched == [], "a secret on either source must suppress the pid everywhere"


def test_sweep_retry_fuse_fail_then_succeed():
    """A transient failure is re-queued to the back; the datapoint still lands."""
    calls = {"n": 0}

    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": []}
        if service == "getMenuAndDataPointList":
            return _tree_frame(dps=[{"PlantItemId": 5, "Txt": "Flaky"}])
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("blip")
        return {"value": "7", "unit": ""}

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    result = asyncio.run(c.sweep())
    assert result.failed == set() and result.empty == set()
    assert calls["n"] == 2, "the failed read must be re-queued and retried"
    assert result.descriptors[0]["name"] == "Flaky"


def test_sweep_retry_fuse_fail_forever():
    """Three attempts, then the datapoint is failed — never empty, so a
    network blip cannot retire a live datapoint; polling retries it."""
    calls = {}

    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": []}
        if service == "getMenuAndDataPointList":
            return _tree_frame(dps=[{"PlantItemId": 6, "Txt": "Dead"}])
        calls[params["plantItemId"]] = calls.get(params["plantItemId"], 0) + 1
        raise RuntimeError("down")

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    result = asyncio.run(c.sweep())
    assert result.failed == {6}
    assert result.empty == set()
    assert calls[6] == client.SWEEP_MAX_ATTEMPTS, "the fuse is three attempts"
    # The fused-out datapoint stays visible: an enabled, unknown entity that
    # polling retries — never a missing entity, and never pre-disabled. Its
    # classification is the unknown-data default: a text sensor.
    assert [d["pid"] for d in result.descriptors] == [6]
    assert result.descriptors[0]["component"] == "sensor"
    assert result.descriptors[0]["numeric"] is False


def _dead_plant_client(pid):
    """A client whose plant has one tree datapoint, and every read of it fails."""
    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": []}
        if service == "getMenuAndDataPointList":
            return _tree_frame(dps=[{"PlantItemId": pid, "Txt": "Pump"}])
        raise RuntimeError("down")

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    return c


def test_sweep_keeps_the_catalogued_kind_of_a_datapoint_that_fuses_out():
    """On a resync a read failure must not reclassify a datapoint the catalog
    already describes: a binary sensor stays one, so its entity stays backed."""
    catalog = [{"pid": 6, "name": "Old name", "slug": "old", "tier": "tree",
                "node": None, "path": None, "component": "binary_sensor"}]
    result = asyncio.run(_dead_plant_client(6).sweep(catalog=catalog))
    assert result.failed == {6}
    assert result.descriptors[0]["component"] == "binary_sensor"


def test_sweep_keeps_the_catalogued_unit_of_a_datapoint_that_fuses_out():
    catalog = [{"pid": 6, "name": "Pump", "slug": "pump", "tier": "tree",
                "node": None, "path": None, "component": "sensor",
                "unit": "°C", "temperature": True, "numeric": True}]
    d = asyncio.run(_dead_plant_client(6).sweep(catalog=catalog)).descriptors[0]
    assert (d["unit"], d["temperature"], d["numeric"]) == ("°C", True, True)


def test_sweep_names_a_fused_out_datapoint_from_the_fresh_tree():
    """Only the kind comes from the catalog; the name is the plant's own."""
    catalog = [{"pid": 6, "name": "Old name", "slug": "old", "tier": "tree",
                "node": None, "path": None, "component": "binary_sensor"}]
    d = asyncio.run(_dead_plant_client(6).sweep(catalog=catalog)).descriptors[0]
    assert (d["name"], d["slug"]) == ("Pump", "pump")


def test_sweep_does_not_let_the_catalog_overrule_a_successful_read():
    """A datapoint that reads is classified by what it read, catalog or not."""
    catalog = [{"pid": 6, "name": "Pump", "slug": "pump", "tier": "tree",
                "node": None, "path": None, "component": "sensor", "numeric": False}]
    c = _plant_client(
        [], {"1": _tree_frame(dps=[{"PlantItemId": 6, "Txt": "Pump"}])},
        {6: ("On", "")}, [],
    )
    d = asyncio.run(c.sweep(catalog=catalog)).descriptors[0]
    assert d["component"] == "binary_sensor"


def test_sweep_logs_why_a_datapoint_fused_out():
    """A datapoint that ends up failed says so once, as a warning naming the
    datapoint and the last error; the attempts before it are debug."""
    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": []}
        if service == "getMenuAndDataPointList":
            return _tree_frame(dps=[{"PlantItemId": 6, "Txt": "Dead"}])
        raise RuntimeError("down")

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    with _logged() as records:
        asyncio.run(c.sweep())
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "6" in warnings[0].getMessage() and "down" in warnings[0].getMessage()
    debugs = [r for r in records if r.levelno == logging.DEBUG]
    assert len(debugs) == client.SWEEP_MAX_ATTEMPTS - 1


def test_sweep_session_expiry_relogs_and_continues():
    """One re-login must not lose the sweep; expiry does not consume an attempt."""
    n = {"getDp": 0}

    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": []}
        if service == "getMenuAndDataPointList":
            return _tree_frame(dps=[{"PlantItemId": 7, "Txt": "Sensor"}])
        n["getDp"] += 1
        if n["getDp"] == 1:
            raise client.SessionExpired("stale")
        return {"value": "1", "unit": ""}

    c = _client_with(ajax)  # _ensure is faked: the re-login path runs against it

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    result = asyncio.run(c.sweep())
    assert result.failed == set()
    assert n["getDp"] == 2


def test_sweep_tree_walk_relogs_on_expiry():
    """The tree walk is part of the sweep: one re-login, then it continues."""
    n = {"menu": 0}

    def ajax(service, **params):
        if service == "getDiagramPage":
            return {"DIE_Dp_Ary": []}
        if service == "getMenuAndDataPointList":
            n["menu"] += 1
            if n["menu"] == 1:
                raise client.SessionExpired("stale")
            return _tree_frame(dps=[{"PlantItemId": 8, "Txt": "Sensor"}])
        return {"value": "1", "unit": ""}

    c = _client_with(ajax)

    async def _entry():
        return "1"

    c._entry_page_id = _entry
    result = asyncio.run(c.sweep())
    assert [d["pid"] for d in result.descriptors] == [8]
    assert n["menu"] == 2


def test_sweep_classifies_faults_and_zeros_as_values():
    """A fault is a report about an unreachable sensor, a zero is a value —
    neither is empty. Only a datapoint that reads no value is empty."""
    tree = {"1": _tree_frame(dps=[
        {"PlantItemId": 1, "Txt": "Flow temp"},
        {"PlantItemId": 2, "Txt": "Sensor"},
        {"PlantItemId": 3, "Txt": "Counter"},
        {"PlantItemId": 4, "Txt": "Mode"},
    ])}
    reads = {
        1: ("Device fault", "°C"),  # unreachable sensor: a report, not empty
        2: ("----", ""),             # the no-reading sentinel
        3: ("0", "%"),               # zero is a value
        4: ("On", ""),
    }
    fetched = []
    c = _plant_client([], tree, reads, fetched)
    result = asyncio.run(c.sweep())

    assert result.empty == {2}
    vals = c._discovered_values
    assert vals[1] == "Device fault" and 1 not in result.empty
    assert vals[3] == "0" and 3 not in result.empty
    by_pid = {d["pid"]: d for d in result.descriptors}
    assert by_pid[1]["numeric"] is True and by_pid[1]["temperature"] is True
    assert by_pid[4]["component"] == "binary_sensor"


def test_sweep_reports_progress():
    """Setup blocks on the sweep; the progress callback is what makes a large
    plant observable instead of a silent hang."""
    tree = {"1": _tree_frame(dps=[
        {"PlantItemId": 1, "Txt": "A"}, {"PlantItemId": 2, "Txt": "B"},
    ])}
    fetched = []
    c = _plant_client([], tree, {1: ("1", ""), 2: ("2", "")}, fetched)
    events = []
    asyncio.run(c.sweep(on_progress=lambda done, total: events.append((done, total))))
    assert events == [(0, 2), (1, 2), (2, 2)]


def test_first_poll_reuses_the_values_sweep_already_read():
    """The sweep reads each value once to classify it; the first read_values()
    must reuse those readings instead of fetching everything a second time."""
    tree = {"1": _tree_frame(dps=[
        {"PlantItemId": 11, "Txt": "A"}, {"PlantItemId": 12, "Txt": "B"},
    ])}
    fetched = []
    c = _plant_client([], tree, {11: ("21.5", "°C"), 12: ("40", "%")}, fetched)
    result = asyncio.run(c.sweep())
    n_after_sweep = len(fetched)
    assert asyncio.run(c.read_values(result.descriptors)) == {11: "21.5", 12: "40"}
    assert len(fetched) == n_after_sweep, "the first poll must not re-read what the sweep cached"


def test_later_polls_read_fresh():
    """The sweep cache is consumed by the first read_values(); the next poll
    must hit the wire again."""
    tree = {"1": _tree_frame(dps=[
        {"PlantItemId": 11, "Txt": "A"}, {"PlantItemId": 12, "Txt": "B"},
    ])}
    fetched = []
    c = _plant_client([], tree, {11: ("21.5", "°C"), 12: ("40", "%")}, fetched)
    result = asyncio.run(c.sweep())
    asyncio.run(c.read_values(result.descriptors))
    asyncio.run(c.read_values(result.descriptors))
    assert sorted(fetched) == [11, 11, 12, 12], "the second poll must re-read from the plant"


# --- naming (const.py: which name a datapoint gets) --------------------------

def _row(pid, caption, path=None, selector=None, node=None):
    return {"pid": pid, "caption": caption, "path": path, "selector": selector, "node": node}


def test_names_unique_captions_stay_bare():
    rows = [_row(1, "Outside temp"), _row(2, "Pump speed")]
    const.assign_names(rows)
    assert [r["name"] for r in rows] == ["Outside temp", "Pump speed"]


def test_names_repeated_captions_get_their_leaf_segment():
    """Same caption under different menus of one controller: the leaf's
    caption tells them apart — "Fault 1" exists in both fault lists."""
    node = {"pid": 10, "name": "0.1 Controller"}
    rows = [
        _row(1, "Fault 1", "Home > 0.1 Controller > Faults current > Local", node=node),
        _row(2, "Fault 1", "Home > 0.1 Controller > Faults current > System", node=node),
    ]
    const.assign_names(rows)
    assert [r["name"] for r in rows] == ["Fault 1 (Local)", "Fault 1 (System)"]


def test_names_degenerate_leaves_use_the_selector_then_the_pid():
    """One leaf carrying identically captioned slots: the tree API's selector
    text separates them when it differs ("Entry 1" under sixteen "Time
    switch 14"s); the pid is the last resort (fault-text leaves carry no
    selector)."""
    node = {"pid": 10, "name": "0.1 Controller"}
    path = "Home > 0.1 Controller > Settings > Message receiver > Message receiver 1 > Holidays/special days"
    rows = [
        _row(187, "Time switch 14", path, "Entry 1", node),
        _row(188, "Time switch 14", path, "Entry 2", node),
        _row(14, "Fault text", "Home > 0.1 Controller > Faults current > Local", None, node),
        _row(17, "Fault text", "Home > 0.1 Controller > Faults current > Local", None, node),
    ]
    const.assign_names(rows)
    names = [r["name"] for r in rows]
    assert names[0] == "Time switch 14 (Entry 1)"
    assert names[1] == "Time switch 14 (Entry 2)"
    assert names[2] == "Fault text (14)"
    assert names[3] == "Fault text (17)"


def test_names_hub_duplicates_get_pid_suffixes():
    """Overview-page datapoints have no tree path; repeated captions on the
    page fall straight to the pid — exactly what the upgrade must preserve."""
    rows = [_row(1311, "Boiler temp setpoint"), _row(1523, "Boiler temp setpoint")]
    const.assign_names(rows)
    assert [r["name"] for r in rows] == [
        "Boiler temp setpoint (1311)", "Boiler temp setpoint (1523)",
    ]


def test_names_are_scoped_per_device():
    """The same caption on two controllers stays bare on both — the device
    separates them, not the name."""
    n1 = {"pid": 10, "name": "A"}
    n2 = {"pid": 20, "name": "B"}
    rows = [_row(1, "Temp", node=n1), _row(2, "Temp", node=n2)]
    const.assign_names(rows)
    assert [r["name"] for r in rows] == ["Temp", "Temp"]


def test_controller_device_name_is_model_role_bus():
    """The four measured controller captions become "<model> <role> (<bus>)".
    The bus address stays in parentheses so the two LMU54 boiler controllers —
    which differ only by it — remain distinct."""
    assert const.controller_device_name("0.1 RVS63.283/109") == "RVS63 Cascade Controller (0.1)"
    assert const.controller_device_name("0.3 LMU54/64") == "LMU54 Boiler Controller (0.3)"
    assert const.controller_device_name("0.4 LMU54/64") == "LMU54 Boiler Controller (0.4)"
    assert const.controller_device_name("0.5 OZW672.16") == "OZW672 Cloud Gateway (0.5)"


def test_controller_device_name_falls_back_to_the_raw_caption():
    """A model outside the lookup, or a caption that does not parse, keeps the
    raw caption — the display name is never invented."""
    assert const.controller_device_name("0.9 XYZ99/12") == "0.9 XYZ99/12"
    assert const.controller_device_name("Some Controller") == "Some Controller"
    assert const.controller_device_name("") == ""


def test_controller_device_id_is_the_plant_id_and_the_controller_pid():
    # The format is the device's identity in the registry: a change here
    # would orphan every existing controller device.
    assert const.controller_device_id("P1", {"pid": 10, "name": "0.1 X"}) == "P1_10"


# --- polling (const.py: what one poll reads) ---------------------------------

def _desc(pid, tier):
    return {"pid": pid, "tier": tier}


def test_poll_read_set_reads_overview_every_poll_and_slices_the_tree():
    active = [_desc(1, "overview")] + [_desc(p, "tree") for p in range(2, 12)]
    read, cursor = const.poll_read_set(active, 0, set(), 8, const.Poll.SLICE)
    assert [d["pid"] for d in read] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert cursor == 8
    read2, cursor2 = const.poll_read_set(active, cursor, set(), 8, const.Poll.SLICE)
    assert [d["pid"] for d in read2] == [1, 10, 11, 2, 3, 4, 5, 6, 7]
    assert cursor2 == 6


def test_poll_read_set_catch_up_reads_the_whole_tree():
    """The poll right after a restart on a persisted catalog refreshes the
    whole tree tier in one go — not just the next slice. The tree must be
    wider than the slice for the two to be distinguishable."""
    active = [_desc(1, "overview")] + [_desc(p, "tree") for p in range(2, 12)]  # 10 tree
    read, _ = const.poll_read_set(active, 0, set(), 8, const.Poll.CATCH_UP)
    assert [d["pid"] for d in read] == [1] + list(range(2, 12))


def test_poll_read_set_startup_first_read_is_the_overview_tier_only():
    """The read Startup blocks on stays fast: no tree datapoint, not even a
    retry, and the slice cursor does not move."""
    active = [_desc(1, "overview")] + [_desc(p, "tree") for p in range(2, 12)]
    read, cursor = const.poll_read_set(active, 4, {3}, 8, const.Poll.OVERVIEW)
    assert [d["pid"] for d in read] == [1]
    assert cursor == 4


def test_first_poll_after_a_setup_hands_over_the_sweeps_values():
    assert const.poll_kind(polls=0, catch_up_pending=False) is const.Poll.HANDOVER


def test_first_poll_of_a_startup_reads_the_overview_tier():
    assert const.poll_kind(polls=0, catch_up_pending=True) is const.Poll.OVERVIEW


def test_poll_after_a_startups_first_read_is_the_catch_up():
    assert const.poll_kind(polls=1, catch_up_pending=True) is const.Poll.CATCH_UP


def test_catch_up_stays_due_until_one_succeeds():
    """A failed catch-up leaves it pending, so later polls try it again."""
    assert const.poll_kind(polls=3, catch_up_pending=True) is const.Poll.CATCH_UP


def test_failed_tree_pids_queues_only_failed_tree_reads():
    """An empty reading is success; only missing tree values need a retry."""
    read_set = [
        {"pid": 1, "tier": "overview"},
        {"pid": 2, "tier": "tree"},
        {"pid": 3, "tier": "tree"},
    ]
    values = {1: "overview", 2: None}
    assert const.failed_tree_pids(read_set, values) == {3}


def test_every_other_poll_reads_a_slice():
    assert const.poll_kind(polls=1, catch_up_pending=False) is const.Poll.SLICE
    assert const.poll_kind(polls=7, catch_up_pending=False) is const.Poll.SLICE


def test_poll_read_set_retry_jumps_the_queue():
    """A tree datapoint that never read successfully is read in the next
    poll, ahead of the slice."""
    active = [_desc(1, "overview"), _desc(2, "tree"), _desc(3, "tree")]
    read, _ = const.poll_read_set(active, 0, {3}, 8, const.Poll.SLICE)
    assert [d["pid"] for d in read] == [1, 3, 2]


def test_poll_read_set_caps_retry_reads_to_the_tree_budget():
    """Retries cannot turn a slice poll into a whole-tree poll."""
    active = [{"pid": 1, "tier": "overview"}] + [
        {"pid": p, "tier": "tree"} for p in range(2, 20)
    ]
    read, _ = const.poll_read_set(
        active, 0, set(range(2, 20)), 8, const.Poll.SLICE
    )
    tree_reads = [d for d in read if d["tier"] == "tree"]
    assert len(tree_reads) == 8
    assert [d["pid"] for d in tree_reads] == list(range(2, 10))


def test_poll_read_set_rotates_retries_and_slice_without_starvation():
    """A retry backlog must not pin one prefix or suppress fresh reads."""
    active = [_desc(1, "overview")] + [
        _desc(p, "tree") for p in range(2, 14)
    ]
    retry_pids = set(range(2, 11))
    read1, cursor = const.poll_read_set(active, 0, retry_pids, 8, const.Poll.SLICE)
    read2, _ = const.poll_read_set(active, cursor, retry_pids, 8, const.Poll.SLICE)
    tree1 = [d["pid"] for d in read1 if d["tier"] == "tree"]
    tree2 = [d["pid"] for d in read2 if d["tier"] == "tree"]
    assert len(tree1) == len(tree2) == 8
    assert set(tree1) | set(tree2) == set(range(2, 14))


def test_poll_read_set_reads_an_overview_datapoint_once_even_when_it_is_queued():
    """The sweep's failures can be on the overview tier, which every poll
    reads anyway: the queue must not read one twice."""
    active = [_desc(1, "overview"), _desc(2, "tree")]
    read, _ = const.poll_read_set(active, 0, {1}, 8, const.Poll.SLICE)
    assert [d["pid"] for d in read] == [1, 2]


def test_poll_read_set_ignores_retry_pids_off_the_tree():
    active = [_desc(1, "overview"), _desc(2, "tree")]
    read, _ = const.poll_read_set(active, 0, {99}, 8, const.Poll.SLICE)
    assert [d["pid"] for d in read] == [1, 2]


def test_a_datapoint_leaves_the_retry_queue_once_it_has_read():
    active = [_desc(2, "tree"), _desc(3, "tree")]
    assert const.retry_pids_left({2, 3}, active, {2: "1.0"}) == {3}


def test_a_datapoint_that_read_empty_leaves_the_retry_queue():
    """An empty reading is a successful read: there is nothing to retry."""
    active = [_desc(2, "tree")]
    assert const.retry_pids_left({2}, active, {2: None}) == set()


def test_a_datapoint_whose_read_failed_again_stays_in_the_retry_queue():
    active = [_desc(2, "tree")]
    assert const.retry_pids_left({2}, active, {}) == {2}


def test_a_datapoint_disabled_in_the_meantime_leaves_the_retry_queue():
    """Its entity is gone from the active set, so nothing would read it."""
    assert const.retry_pids_left({2}, [_desc(3, "tree")], {}) == set()


def test_poll_read_set_empty_tree():
    active = [_desc(1, "overview")]
    read, cursor = const.poll_read_set(active, 0, set(), 8, const.Poll.SLICE)
    assert [d["pid"] for d in read] == [1]
    assert cursor == 0


def test_poll_read_set_refuses_a_handover_poll():
    # A handover poll takes the sweep's values; asking for its read set is a
    # caller's mistake and must not quietly return one.
    try:
        const.poll_read_set([_desc(1, "overview")], 0, set(), 8, const.Poll.HANDOVER)
    except ValueError:
        pass
    else:
        raise AssertionError("a handover poll was given a read set")


def test_dialog_counts_add_up():
    """A fresh setup: found = enabled + disabled, every empty datapoint is
    pre-disabled, and failed is a subset of enabled that polling will retry."""
    descs = [{"pid": p, "component": "sensor"} for p in range(398)]
    found, enabled, disabled, failed = const.dialog_counts(
        descs, set(range(162)), {200, 201, 202}
    )
    assert (found, enabled, disabled, failed) == (398, 236, 162, 3)
    assert found == enabled + disabled


def _counted(entity_id, unique_id, disabled_by):
    return types.SimpleNamespace(
        domain=entity_id.split(".")[0], unique_id=unique_id, disabled_by=disabled_by
    )


def test_dialog_counts_keep_an_existing_entitys_state_on_reconfigure():
    """Pre-disable touches only new entities, so the dialog must not announce
    it for existing ones: an empty datapoint the user enabled stays enabled,
    and one with a reading the user disabled stays disabled."""
    descs = [{"pid": p, "component": "sensor"} for p in [1, 2, 3]]
    regs = [
        _counted("sensor.a", "e1_1", None),    # empty, but the user enabled it
        _counted("sensor.b", "e1_2", "user"),  # has a reading, user disabled it
    ]
    counts = const.dialog_counts(descs, {1, 3}, set(), "e1", regs)
    assert counts == (3, 1, 2, 0)  # enabled: 1; disabled: 2 (kept) and 3 (new, empty)


def test_dialog_counts_treat_a_datapoint_on_a_new_platform_as_new():
    """The old platform's entity stays behind unbacked; its state does not
    carry over to the new one."""
    descs = [{"pid": 1, "component": "binary_sensor"}]
    regs = [_counted("sensor.a", "e1_1", "integration")]
    assert const.dialog_counts(descs, set(), set(), "e1", regs) == (1, 1, 0, 0)


def test_dialog_counts_do_not_promise_a_retry_for_a_disabled_datapoint():
    """Polling skips disabled entities, so a failed datapoint whose entity
    stays disabled is not among those that will be retried."""
    descs = [{"pid": p, "component": "sensor"} for p in [1, 2]]
    regs = [_counted("sensor.a", "e1_1", "user")]
    assert const.dialog_counts(descs, set(), {1, 2}, "e1", regs) == (2, 1, 1, 1)


# --- selection (const.py: which datapoints to poll) ------------------------

def _dp(pid):
    return {"pid": pid, "component": "sensor"}


def _reg(unique_id, config_entry_id, disabled_by, domain="sensor"):
    return types.SimpleNamespace(
        unique_id=unique_id, config_entry_id=config_entry_id,
        disabled_by=disabled_by, domain=domain,
    )


def test_datapoint_uid_is_the_shared_format():
    """The unique_id format is '<entry_id>_<pid>'; pinned so entity creation
    and the poll filter (both via datapoint_uid) cannot drift apart."""
    assert const.datapoint_uid("e1", 42) == "e1_42"
    assert const.datapoint_uid("e1", "42") == "e1_42"


def test_no_registry_entries_polls_nothing():
    """No registry entries means no entities exist — every datapoint is
    skipped, not polled (ADR 0001: no entity, no reads)."""
    d = [_dp(1), _dp(2)]
    assert const.active_descriptors(d, "e1", []) == []


def test_disabled_datapoint_of_this_entry_is_skipped():
    d = [_dp(1), _dp(2), _dp(3)]
    regs = [
        _reg("e1_1", "e1", None),
        _reg("e1_2", "e1", object()),  # any truthy disabled_by counts
        _reg("e1_3", "e1", None),
    ]
    assert const.active_descriptors(d, "e1", regs) == [_dp(1), _dp(3)]


def test_disabled_by_any_reason_is_skipped():
    """user, integration, device, area, config-entry: all truthy, all skipped."""
    d = [_dp(1), _dp(2)]
    regs = [_reg("e1_1", "e1", "DisabledByUser"), _reg("e1_2", "e1", "DisabledByDevice")]
    assert const.active_descriptors(d, "e1", regs) == []


def test_other_config_entries_are_ignored():
    """A disabled entity from another config entry must not disable ours —
    even when its unique_id would collide with one of ours."""
    d = [_dp(1)]
    regs = [_reg("e1_1", "OTHER", "user"), _reg("e1_1", "e1", None)]
    assert const.active_descriptors(d, "e1", regs) == d


def test_datapoint_missing_from_registry_is_skipped():
    """A datapoint whose entity is gone — deleted by the user, or never
    created because setup did not run — is not polled: no entity, no reads
    (ADR 0001). Only a registry entry that exists and is enabled keeps a
    datapoint active."""
    d = [_dp(1), _dp(2)]
    regs = [_reg("e1_1", "e1", None)]  # only pid 1 has an enabled entity
    assert const.active_descriptors(d, "e1", regs) == [_dp(1)]


def test_dead_entity_on_another_platform_does_not_keep_a_datapoint_polled():
    """A datapoint that changed platform leaves its old entity behind, dead
    but still enabled. Only the entity on the datapoint's own platform decides
    whether it is polled."""
    d = [{"pid": 1, "component": "binary_sensor"}]
    regs = [
        _reg("e1_1", "e1", None, domain="sensor"),
        _reg("e1_1", "e1", "user", domain="binary_sensor"),
    ]
    assert const.active_descriptors(d, "e1", regs) == []


def test_enabled_datapoint_with_none_disabled_by_is_kept():
    d = [_dp(1), _dp(2)]
    regs = [_reg("e1_1", "e1", None), _reg("e1_2", "e1", "user")]
    assert const.active_descriptors(d, "e1", regs) == [_dp(1)]


# --- resync (const.py: which entities a sweep leaves unbacked) -------------

def _ent(entity_id, unique_id):
    return types.SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".")[0], unique_id=unique_id
    )


def test_startup_works_with_the_datapoints_that_have_an_entity():
    """Startup never creates entities: a catalog datapoint whose entity is
    gone is left out of the working set (ADR 0001)."""
    catalog = [_dp(1), _dp(2)]
    regs = [_reg("e1_1", "e1", None)]
    assert const.provisioned_descriptors(catalog, "e1", regs) == [_dp(1)]


def test_startup_keeps_a_datapoint_whose_entity_is_disabled():
    """Disabled is not gone: the entity exists, so the datapoint stays in the
    working set and only the poll filter skips it."""
    regs = [_reg("e1_1", "e1", "user")]
    assert const.provisioned_descriptors([_dp(1)], "e1", regs) == [_dp(1)]


def test_startup_does_not_count_an_entity_on_another_platform():
    catalog = [{"pid": 1, "component": "binary_sensor"}]
    regs = [_reg("e1_1", "e1", None, domain="sensor")]
    assert const.provisioned_descriptors(catalog, "e1", regs) == []


def test_entity_of_a_datapoint_still_on_the_plant_is_backed():
    d = [{"pid": 1, "component": "sensor"}]
    assert const.unbacked_entity_ids(d, "e1", [_ent("sensor.a", "e1_1")]) == []


def test_entity_of_a_datapoint_gone_from_the_plant_is_unbacked():
    d = [{"pid": 1, "component": "sensor"}]
    regs = [_ent("sensor.a", "e1_1"), _ent("sensor.b", "e1_2")]
    assert const.unbacked_entity_ids(d, "e1", regs) == ["sensor.b"]


def test_entity_on_the_platform_its_datapoint_left_is_unbacked():
    """An empty datapoint is a text sensor; once it reads On/Off a later sweep
    makes it a binary sensor under the same unique_id. The old sensor entity
    stays behind, never updated."""
    d = [{"pid": 1, "component": "binary_sensor"}]
    regs = [_ent("sensor.a", "e1_1")]
    assert const.unbacked_entity_ids(d, "e1", regs) == ["sensor.a"]


def _main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} passed")


if __name__ == "__main__":
    _main()
