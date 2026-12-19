# Persist the datapoint catalog with the config entry

A restart that re-swept the plant (~400 datapoints, ~6 minutes) blocked entry
setup on every Home Assistant start and every options-change reload. We decided
to persist the sweep's descriptors (~40–50 KB) with the config entry, so a
restart loads them and skips the tree walk and the classification reads, and to
schedule a one-time catch-up poll — the whole tree tier, ~2.7 minutes — right
after the fast overview-only first read, so no entity sits behind "unknown" for
a full slice cycle. Re-sweeping at startup was rejected as too slow; the
catch-up is just a wider read set for that one poll, fitting the per-poll
read-set seam rather than a separate read path. Startup requests that poll as
soon as its entities exist, so it does not wait out a scan interval; the
request runs in the background, because the read is too long to hold up Home
Assistant's start.

## Consequences

- The config entry carries ~40–50 KB of stored descriptor data.
- Emptiness is not re-derived on restart — the registry already carries the
  disabled state, and the catch-up reads only active datapoints. Reconfigure
  remains the resync point.