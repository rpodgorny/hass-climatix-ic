# Climatix IC API — measured behavior, performance limits, dead ends

Engineering notes from read-only probes against a live plant (December 2026),
during the investigation of issues #1 (info-menu datapoints) and #2 (empty
discovery) and while exploring whether the integration could read the whole
device tree faster. Everything below is **measured, not inferred**; reproduction
recipes are at the end.

**Test plant**: a cascade heating installation — RVS63 cascade controller,
2× LMU54 boiler controllers, OZW672 cloud gateway. One diagram page
(`Home > kotelna`, 30 datapoints); device tree with **373 unique datapoints**
(63 menu nodes, plus 28 `PlantItemId: 0` separator entries). The value
snapshot is deliberately not stored here (plant-specific and ephemeral);
shapes, counts and categories are.

## TL;DR — read before optimizing

1. **`getDp` is the only value endpoint.** No bulk read exists — not in the
   service vocabulary, not as a parameter, not server-rendered. The official
   web app reads one datapoint per request as well (code below).
2. **The server serializes requests per session** (~0.56 s each). Client-side
   parallelism is useless: 30 DPs took 23–25 s at *every* concurrency from
   k=1 to k=16 (flat curve).
3. **Multiple sessions buy ~27%, no more** — the bottleneck is per
   plant/account, not per session.
4. Therefore the read path is **already optimal** (per-DP `getDp` is the
   platform's own primitive). The only levers are *what* to read and *how
   often* — selection + tiered/cursor cadence (see Design implications).
5. A full-tree poll (373 DPs ≈ 4.5 min of reads) **cannot fit** the default
   120 s scan interval (`const.py`). Do not try to make it fit by speeding
   up reads — items 2–3 are measured dead ends.

## Service catalog

Mined from string literals across the RemoteWeb app's JS assets (all assets
referenced by `main.app`), cross-checked by calling them:

- **Read (safe)**: `getAllDiagrams`, `getAllDocuments`, `getDeviceList`,
  `getDevicesInDiagramPage`, `getDiagramPage`, `getDp`, `getEniStateMenu`,
  `getEniStatePlant`, `getMenuAndDataPointList`, `getPossibleDiagramNodes`,
  `getWebserverState`.
- **Write (never call from the integration)**: `setDiagramPage`,
  `createDiagramPage`, `copyDiagramPage`, `deleteDiagramPage`,
  `uploadDiagramPage*`.

Unknown service names return `{"error": …}`. Guessed bulk names
(`getDpValues`, `getAllDp`, `getDpList`, `readValues`, `getDpData`,
`getValues`) all error. Caveat: mining sees what clients reference; a
server-side-only service nobody calls would be unusable anyway.

## Response shapes (measured)

### `getDiagramPage(plantItemId)`
Top keys: `DIE_Dp_Ary`, `DIE_Lnk_Ary`, `DIE_Pix_Ary`, `DIE_Txt_Ary`,
`DIP_Info`, `plantItemId`, `service`. **Layout only — no values** (verified:
no key containing "val" anywhere in an entry). Each `DIE_Dp_Ary[i]`:

- `DpTxt_Obj`: label + style — `Txt`, `TxtShort`, `ShortTxt`, font/color/
  size, `X`, `Y`, `Width`, `Height`, `Align`, `Wrap`, …
- `Dp_Obj`: `PlantItemId`, `DevAddr`, `FldBus`, `FldOffs`, `FlnAddr`,
  `NameId`, `RepId`, `OrderIdx`, `IsArr`, `DpWr`, + style fields.

### `getMenuAndDataPointList(plantItemId[, view])`
`{Menues: [{PlantItemId, Txt}], DataPoints: [{Txt, TxtShort, TxtForSelector,
PlantItemId}]}`. Called without params it returns the top-level device tree
(`Menues` only, `DataPoints` empty). The `view=diagram` param the web app
sends is **irrelevant** — leaf nodes return their DPs regardless. Separator
entries carry `PlantItemId: "0"` and no caption — skip them. The tree is
walked from node `"1"` ("Home"), recursing `Menues[].PlantItemId`.

The top-level menus under `"1"` are the **controllers** — one per physical
unit — and their `Txt` is a caption of the form "<bus address> <model>
<suffix>": `"0.1 RVS63.283/109"` (RVS63 cascade controller), `"0.3 LMU54/64"`
and `"0.4 LMU54/64"` (the two LMU54 boiler controllers, told apart only by
the bus address), `"0.5 OZW672.16"` (OZW672 cloud gateway). The suffix is a
Siemens type designation rather than a bare node address (`OZW672.16` is the
catalog key for the "Web Server for 16 LPB devices"). The integration's
device naming reads the bus address and model out of this caption — the model
is the leading token — see `controller_device_name` in const.py. These
captions come from a single test plant, and `LMU54/64` may be a label for a
Siemens product family rather than a clean model-plus-suffix split. The naming
code is unaffected either way: it matches the extracted model exactly and
leaves any model it does not list with its raw caption, so an unrecognised
controller is never given a wrong name.

### `getDp(plantItemId)`
`{service, plantItemId, value, unit, hasEni}` — `value` is a
right-aligned whitespace-padded string (`"        5.6"`, client strips it).
The API-doc comment in `common.js` also lists `eniThreshold` and
`state: "ok/notOk/notUpdated"`; not observed on `hasEni: "false"` DPs
(likely ENI-relevant DPs only). **Batch params do not work**:
`plantItemId=1038,931` returns only the first DP's value (server parse
quirk); `plantItemIds=…` returns empty.

### Others
- `getAllDiagrams` → `{Diagrams: [{TreePath, PlantItemId}]}` — all diagram
  pages of the plant; `TreePath` is HTML-escaped (`"Home &gt; kotelna"`).
  Test plant has exactly one page; other installations may have more
  (relevant to issue #2: an empty entry page does not mean an empty plant).
- `getDevicesInDiagramPage` → `{Devices: [{DevName, DevAddr}]}` — no values.
- `getEniStatePlant` → `{state, text}` — one summary string
  (e.g. `"not ok"` / `"3 Green limits crossed"`).
- `getEniStateMenu` → `{state, actualNoOfIndicatedSignals, maxNoOfIndicatedSignals}`.
- `main.app` (~10.6 KB) is a **shell**: entry `plantItemId` (input
  `#plantItemId`, parsed by `client._entry_page_id()`), JS asset references,
  UI string inputs. **Zero `dp` divs.** `?section=…&id=…` params are a
  no-op (identical byte count for every section value tried); `diagram.app`
  and `site.app` do not exist. **No page is server-rendered with values** —
  the diagram view is built client-side from `getDiagramPage` JSON.

## Datapoint model (plant-wide facts)

- **One pid namespace** shared by diagram-page DPs and device-tree DPs
  (same `PlantItemId` = same datapoint in both).
- **Duplicate captions with different pids are common** (test plant: two
  "Boiler temp setpoint" reading 0.0 vs 28.0 °C; two "Pump speed" 0 vs 98 %;
  "Status heating circuit 1" as both pid 824 and 1046). Entity naming must
  disambiguate — `assign_names()` already appends `(pid)` for repeated captions.
- **Absent bus sensors return the literal `"Device fault"`** (with a unit
  attached, e.g. `"Device fault °C"`). It is not special-cased in `get_dp`:
  because a unit arrives, `describe()` classifies it numeric and `float()`
  then fails, so the sensor reports **unknown** — unavailable in effect,
  which is the outcome you want. (Unit-less it would classify as text and
  publish the literal.)
- Categories present in the tree but *not* on the overview page (test plant):
  clock/time; time-switch programs (per-day On/Off windows + "standard
  values" flags); holiday programs (8 periods × first/last day + operating
  level); heating-circuit setpoints (reduced, frost, heating-curve slope,
  summer/winter changeover); DHW (operating mode, readiness temperature);
  service/special operation (eco, chimney sweep, manual); **diagnostics
  producer (energy yield in kWh, operating hours in h** — the family issue
  #1 asks about; e.g. pids 904–906, 916 on the test plant); info (error +
  maintenance signals and origins, outside-temp min/max, component statuses,
  plaster dry-up); controller config flags; room-heating limits (min/max
  setpoint, time-switch reduction); diagnosis (error signal, diagnostic
  code); LPB local sensor values; fault inputs; OZW672 fault slots (local:
  Fault + Fault text pairs; system: device name/fault/text/segment/device
  number/device type per slot); time of day/date; message-receiver settings
  (send-message schedules, holidays/special days); **device information
  (software version, build, hardware version, production number — exactly
  what bug reports need** — plus an *activation key*: a license secret,
  never expose it); Ethernet config (DHCP, IP/mask/gateway/DNS ×2, physical
  address).
- Pids are per controller family (the object dictionary is standardized),
  so lookup tables keyed on captions/pids transfer across plants of the
  same hardware — but verify per installation.

## Performance (measured, cloud round-trips, December 2026)

| measurement | result |
|---|---|
| single `getDp`, isolated (n=10) | min 0.50 / avg 0.56 / max 0.64 s |
| 30 DPs, one session, k=1 / 4 / 8 / 16 parallel | 25.1 / 23.0 / 23.8 / 24.3 s — **flat** |
| effective s/DP under sustained load | 0.77–0.84 s |
| 30 DPs split 15/15 across **two sessions**, concurrent | 18.3 s (~27 % better than 25.1 s) |
| second login + `_open_remoteweb()` | 5.7 s; first session **survives** (account allows concurrent sessions) |
| full tree: 373 DPs + 63 menu calls | ~5.4 min (with 0.15 s delays); ~4.5 min pure reads |
| current 30-DP poll | 21–26 s vs `DEFAULT_SCAN_INTERVAL = 120 s` (`const.py`, min 30) |

Extrapolations: full-tree poll every 120 s — impossible. Every 600 s —
>50 % duty cycle, and it scales linearly with plants. Two sessions do not
rescue it (373 DPs ≈ 4 min even split).

## Dead ends — do not retry

1. **Bulk value service.** Does not exist: exhaustive service vocabulary
   (above), guessed bulk names all error, batch params ignored or empty,
   `getDiagramPage` carries no values.
2. **Server-rendered values.** `main.app` is a 10.6 KB shell with zero
   `dp` divs; `?section=…&id=…` changes nothing; `diagram.app`/`site.app`
   error. The diagram view is client-built.
3. **Client-side parallelism within a session.** Flat curve k=1…16 —
   the server serializes per session. *Bench trap*: comparing a sequential
   run with a per-call sleep against a parallel run without one made
   parallelism look ~18 % better than it is; the clean curve is flat within
   noise. Always compare like-for-like.
4. **Multiple sessions.** ~27 % ceiling (plant/account-level bottleneck);
   concurrent logins are tolerated (session 1 survives), but note the TOTP
   replay guard: `client.totp()` keeps a **module-global** `_last_totp_counter`
   and sleeps until the next 30 s window if the current code was used —
   concurrent logins must stagger codes.
5. **"The web app must batch somehow."** Refuted by its own code, below.

## How the official web app reads values (`common.js`, verbatim)

```js
/* begin datapoint update */
var DataPoints = new Array();  var ID = 0;  var UpdateDataPointActive = true;

function updateNextDataPoint() {
    if (UpdateDataPointActive) {
        if (ID == DataPoints.length - 1) { ID = 0; } else { ID++; }
        DPTimer = setTimeout('updateDataPoint()', 250);
    }
}
// updateDataPoint() fetches:
//   service=getDp&plantItemId=' + DataPoints[ID].substr(2)
```

A **chained round-robin: one `getDp` per tick**, cycling forever. Refinements
that matter for mimicking it:

- The polled set is **whatever `dp<id>` divs are on the currently rendered
  page** — `initDataPointUpdate()` scans the DOM (each id once) and also
  collects `unit*` divs into `DataPointUnits`. The web app never polls a
  datapoint that is not on screen; tree datapoints are fetched only when the
  user navigates to their page.
- 250 ms is the **gap between fetches**, and the chain is strictly
  sequential (`complete:` → `updateNextDataPoint()` → `ID++` (wraps) →
  `setTimeout(..., 250)`). Each DP is really revisited every ~0.85 s
  (250 ms + ~0.6 s request); a full pass over 30 DPs ≈ 25 s.
- `PlantItemId == 0` entries render "? ? ?" locally **without a fetch**;
  fetch errors render "---". Updates pause in edit view
  (`UpdateDataPointActive = false`, `diagram_infra.js`).
- `setNextDataPoint(id)` is a separate one-shot fetch helper outside the
  cycle (e.g. after the value-correction dialog).

### Complete timer map (all 18 assets)

| timer | period | what it does | network? |
|---|---|---|---|
| DP round-robin (`updateDataPoint`) | 250 ms between chained fetches (~0.85 s/DP, ~25 s/pass of 30) | `getDp` for the next current-page `dp<id>` div | yes — 1 per tick |
| `updateAlarmState` | 20 s | `getWebserverState` → alarm zone; **on the faults section it becomes `location.reload()` — a full page reload every 20 s** | yes — 1 call (or full reload) |
| `updateEniStatePlant` | 20 s | `getEniStatePlant` → ENI summary badge | yes — 1 call |
| `RefreshPeriodPix` | 60 s (`refresh_period_time`) | re-renders animated diagram elements from the already-loaded `DIE_Pix_Ary` | **no** |
| `IconRun` | 1 s | cycles animated icon PNGs (only when `Max > 1`) | no |
| `RefreshProgressbarTimer` | 1 s | upload progress UI | no |

So the web app's entire network update profile is **one DP cursor over the
current page + two single-call 20 s pollers**. There is no second datapoint
round-robin, and no background polling of off-page datapoints. Failure
handling: `alarmFailCtr`/`cloudFailCtr` give up after >3 consecutive
failures. The web app is not *fast* — it *trickles*: layout paints instantly,
values fill one-by-one, nothing is ever more than ~25 s stale. The
integration speaks the identical protocol; it just does honest full sweeps
instead of a rotation.

## Design implications

The read path cannot be improved (per-DP `getDp` **is** the platform
primitive). The levers are selection and cadence:

- **Fast tier**: the overview page, sweep of every **enabled** datapoint
  every `scan_interval` (disabled entities are skipped — 30 DPs ≈ 25 s at
  the 120 s default, comfortable headroom, and the sweep shrinks as
  entities are disabled).
- **Slow tier**: tree datapoints via a **cursor** — N DPs per tick (e.g.
  8/tick ⇒ full cycle of 373 in ~93 min, ~5 % duty cycle, constant load
  regardless of tree size). Mirrors the platform's own idiom; freshness
  is a non-issue for operating hours, versions, fault texts.
- **Selection**: skipping disabled entities is now in place (the
  coordinator filters them via the entity registry each poll). Config/YAML
  selection for anything that must be fresher than the cursor gives is
  still open — converges with issue #2's YAML request.
- Resolved during implementation (Dec 2026): `TxtForSelector` differs from the caption on exactly the 128 schedule-slot datapoints ("Time switch 14" → "Entry 1"…"Entry 16", "Send messages 1" → the weekday names), with no collisions inside their leaves — it disambiguates every degenerate schedule leaf and beats pid suffixes there. Fault-text leaves carry no selector (selector == caption) and fall through to the pid suffix. Shipped naming rule: caption → leaf segment → selector → pid.
- Future hook: `getDp`'s `hasEni`/`eniThreshold`/`state` +
  `getEniStatePlant`/`getEniStateMenu` could back an ENI energy-indicator
  feature.
- Future (radek, Dec 2026): adaptive per-datapoint cadence — remember when each
  datapoint last changed and read static ones less and less (exponential
  backoff, or change-driven). The two-tier poll must therefore compute its
  read set per poll and keep cadence a per-datapoint property, so this layers
  on by replacing cursor position with per-datapoint next-due. Its manual twin
  — a per-entity interval or tier override — is what radek wants to reach for
  later; keep the seam open for it.
- Cheap-summary precedent: the web app's 20 s single-call pollers
  (`getWebserverState`, `getEniStatePlant`) show that alarm/energy *badges*
  cost ~1 request per cycle each — worth mirroring as low-cost sensor
  entities independent of the DP cursor.

## Reproducing the measurements

- Env: repo `.venv` with `aiohttp`; credentials via env vars or a 600-mode
  file — **never committed**. Plant id from `list_plants()`.
- Login flow: `ClimatixClient.login()` → `list_plants()` → set `plant_id`
  → `_open_remoteweb()` (RemoteWeb proxy + `main.app` for the SessionId).
- Tree walk: `getMenuAndDataPointList(plantItemId=N, view=diagram)` from
  node `"1"`, recurse `Menues`, collect `DataPoints`, skip pid `"0"`.
  ~63 calls for 373 DPs on the test plant.
- Bench: time N × `get_dp(pid)` sequentially vs `asyncio.gather` under
  `asyncio.Semaphore(k)`. Two-session test: a second `ClimatixClient` with
  its own `aiohttp.ClientSession(cookie_jar=CookieJar(quote_cookie=False))`,
  then split the pid list across both and `gather`.
- Politeness: 0.15 s delay between calls in sweeps; the server absorbed
  ~460 requests in 5.4 min without issue.
- The probe scripts used were throwaway (`/tmp/climatix_probe*.py`,
  `/tmp/climatix_sweep.py`, which wrote a value snapshot to
  `/tmp/climatix_sweep_report.md` + `.json`: the 30 overview-page DPs plus
  the 368 tree DPs not on that page — 373 tree total, 5 overlap). `/tmp` is
  wiped on reboot; the snapshot was plant-specific and is intentionally not
  committed.
