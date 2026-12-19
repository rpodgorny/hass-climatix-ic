"""Constants for the Climatix IC integration."""

from __future__ import annotations

import enum
import logging
import re
from collections import Counter
from collections.abc import Iterable

DOMAIN = "climatix_ic"
LOGGER = logging.getLogger(__package__)

MANUFACTURER = "Siemens"

CONF_TOTP_SECRET = "totp_secret"
CONF_PLANT_ID = "plant_id"
CONF_SCAN_INTERVAL = "scan_interval"
# The datapoint catalog persisted with the entry (client.sweep's output), so a
# Startup reloads it instead of re-sweeping the plant for minutes.
CONF_DESCRIPTORS = "descriptors"

DEFAULT_SCAN_INTERVAL = 120  # seconds; the overview tier is re-read every poll
MIN_SCAN_INTERVAL = 30

# Tree-tier datapoints read per poll, on top of the overview tier. 8 keeps the
# poll's duty near a quarter at the default interval (8 × ~0.8 s ≈ 6.4 s of
# reads over the ~24 s overview sweep) and cycles the test plant's 206 active
# tree datapoints in ~26 polls ≈ 52 minutes. One constant by design: the
# adaptive per-datapoint cadence will replace the cursor, not widen this.
TREE_SLICE_WIDTH = 8


def datapoint_uid(entry_id: str, pid: int | str) -> str:
    """The HA unique_id for one datapoint.

    Single source of truth for the format: entity.py uses it when it creates the
    entity, and the coordinator uses it to map a registry entry back to the
    datapoint it belongs to. Keep both sides in sync through this.
    """
    return f"{entry_id}_{pid}"


def entity_key(entry_id: str | None, descriptor: dict) -> tuple[str, str]:
    """(platform, unique_id) of the entity that represents a datapoint.

    The entity registry keys entities by platform as well as unique_id, so a
    unique_id alone does not name one entity: a datapoint that changed
    platform leaves its old entity behind under the same unique_id.
    """
    return descriptor["component"], datapoint_uid(entry_id, descriptor["pid"])


def controller_device_id(plant_id: str, node: dict) -> str:
    """The HA device identifier of a controller device.

    The format is part of the device's identity: changing it would make every
    controller a new device and orphan the existing ones.
    """
    return f"{plant_id}_{node['pid']}"


# Climatix controller models and their role, for descriptive device names. The
# device tree carries only a raw caption per controller: a bus address, then the
# model and a suffix (e.g. "0.1 RVS63.283/109"). The table maps each model to
# its role for the models measured on the test plant; one not listed keeps its
# raw caption. Extend it as other installations confirm more roles.
CONTROLLER_ROLES = {
    "RVS63": "Cascade Controller",
    "LMU54": "Boiler Controller",
    "OZW672": "Cloud Gateway",
}

_CONTROLLER_CAPTION = re.compile(r"^(\d+\.\d+)\s+([^./\s]+)")


def controller_device_name(caption: str) -> str:
    """A descriptive device name for a controller, built from its tree caption.

    The caption is a bus address, then the model and a suffix (e.g. "0.1
    RVS63.283/109" gives bus "0.1", model "RVS63"). A model in CONTROLLER_ROLES
    is named "<model> <role> (<bus>)", e.g. "RVS63 Cascade Controller (0.1)";
    the bus address is kept so the two boiler controllers can still be told
    apart. A caption that does not parse, or a model outside the table, falls
    back to the raw caption.
    """
    m = _CONTROLLER_CAPTION.match(caption)
    if m is None:
        return caption
    bus, model = m.group(1), m.group(2)
    role = CONTROLLER_ROLES.get(model)
    if role is None:
        return caption
    return f"{model} {role} ({bus})"


def _leaf(path: str | None) -> str | None:
    """The last segment of a tree path, or None for a datapoint off the tree."""
    return path.rsplit(">", 1)[-1].strip() if path else None


def assign_names(rows: list[dict]) -> None:
    """Give every discovery row its display name, disambiguating per device.

    Rows are dicts with pid, caption, path (full tree path or None), selector
    (the tree API's per-datapoint text or None) and node (the top-level tree
    node or None for the plant hub). Mutates each row, setting "name".

    The name is the caption when it is unique within the device. Repeated
    captions are separated by a path segment — the leaf menu's caption — when
    that tells them apart; otherwise by the selector text the tree API carries
    ("Entry 1" under sixteen identically captioned schedule slots); failing
    both, by the datapoint id. Measured on the test plant: the selector
    separates every degenerate schedule leaf (128 datapoints, no collisions),
    while fault-text leaves carry no selector and fall through to the pid.
    """
    groups: dict[object, list[dict]] = {}
    for r in rows:
        key = r["node"]["pid"] if r["node"] else None
        groups.setdefault(key, []).append(r)
    for group in groups.values():
        counts = Counter(r["caption"] for r in group)
        if all(counts[r["caption"]] == 1 for r in group):
            for r in group:
                r["name"] = r["caption"]
            continue
        leaf_counts = Counter((r["caption"], _leaf(r["path"])) for r in group)
        sel_counts = Counter((r["caption"], r["selector"]) for r in group)
        for r in group:
            cap = r["caption"]
            if counts[cap] == 1:
                r["name"] = cap
                continue
            leaf = _leaf(r["path"])
            if leaf and leaf_counts[(cap, leaf)] == 1:
                r["name"] = f"{cap} ({leaf})"
                continue
            sel = r["selector"]
            if sel and sel != cap and sel_counts[(cap, sel)] == 1:
                r["name"] = f"{cap} ({sel})"
                continue
            r["name"] = f"{cap} ({r['pid']})"


class Poll(enum.Enum):
    """What one poll reads."""

    # The first poll after a Setup: the sweep just read every value, so they
    # are handed to the entities as they are.
    HANDOVER = "handover"
    # The first poll of a Startup, the one the entry load blocks on: the
    # overview tier only, so it is fast and bad credentials still fail the
    # load.
    OVERVIEW = "overview"
    # The poll after that: the whole tree tier once, so no entity waits a
    # full slice cycle for its first value (ADR 0002).
    CATCH_UP = "catch_up"
    # Every other poll: the overview tier and a rotating slice of the tree
    # tier (ADR 0003).
    SLICE = "slice"


def poll_kind(polls: int, catch_up_pending: bool) -> Poll:
    """Which kind of poll comes next.

    `polls` counts the polls that succeeded so far. `catch_up_pending` is
    set by a Startup and cleared once a catch-up poll succeeds, so a failed
    catch-up is tried again instead of leaving the tree tier stale for a
    whole slice cycle.
    """
    if polls == 0:
        return Poll.OVERVIEW if catch_up_pending else Poll.HANDOVER
    return Poll.CATCH_UP if catch_up_pending else Poll.SLICE


def poll_read_set(
    active: list[dict],
    cursor: int,
    retry_pids: list[int],
    width: int,
    kind: Poll,
) -> tuple[list[dict], int]:
    """The descriptors a poll of `kind` reads, and the tree cursor to keep.

    The overview tier is read every poll; the tree tier in a rotating slice of
    `width`, the whole tier on a catch-up poll, and not at all on a Startup's
    first read. Datapoints in `retry_pids` (tree tier, never read
    successfully) jump the slice until they have read once. Computing the
    read set per poll is what keeps the cadence a per-datapoint property —
    the seam the adaptive backoff layers onto.

    A handover poll has no read set: it takes the sweep's values for every
    descriptor, active or not.
    """
    if kind is Poll.HANDOVER:
        raise ValueError("a handover poll reads the sweep's cache, not a read set")
    overview = [d for d in active if d["tier"] == "overview"]
    if kind is Poll.OVERVIEW:
        return overview, cursor
    tree = [d for d in active if d["tier"] == "tree"]
    if kind is Poll.CATCH_UP:
        return overview + tree, cursor
    retry_set = set(retry_pids)
    retry = [d for d in tree if d["pid"] in retry_set]
    n = len(tree)
    if n:
        start = cursor % n
        slice_ = [tree[(start + i) % n] for i in range(min(width, n))]
        new_cursor = (cursor + len(slice_)) % n
    else:
        slice_, new_cursor = [], 0
    read = overview + retry + [d for d in slice_ if d["pid"] not in retry_set]
    return read, new_cursor


def dialog_counts(
    descriptors: list[dict],
    empty: set[int],
    failed: set[int],
    entry_id: str | None = None,
    registry_entries: Iterable = (),
) -> tuple[int, int, int, int]:
    """(found, enabled, disabled, failed) for the confirmation dialog.

    The counts state what the entity set will be once the entry is set up,
    not what the sweep read. A datapoint whose entity already exists on its
    platform keeps that entity's state: pre-disable applies only to new
    entities, so on a reconfigure an empty datapoint the user enabled stays
    enabled and one the user disabled stays disabled. A new datapoint is
    disabled when it is empty. An initial Setup passes no `registry_entries` —
    any iterable of entity-registry entries exposing `.domain`, `.unique_id`
    and `.disabled_by` — so every empty datapoint counts as disabled.

    found = enabled + disabled; failed is the subset of enabled that polling
    will retry — a read error never pre-disables, and a disabled entity is
    not polled.
    """
    existing = {
        (r.domain, r.unique_id): bool(r.disabled_by) for r in registry_entries
    }
    disabled = set()
    for d in descriptors:
        if existing.get(entity_key(entry_id, d), d["pid"] in empty):
            disabled.add(d["pid"])
    found = len(descriptors)
    return found, found - len(disabled), len(disabled), len(failed - disabled)


def provisioned_descriptors(
    catalog: list[dict], entry_id: str, registry_entries: Iterable
) -> list[dict]:
    """The catalog's descriptors that have an entity: Startup's working set.

    `registry_entries` is any iterable of the entry's entity-registry entries
    exposing `.domain` and `.unique_id`. Startup reads the catalog and never
    creates entities, so a datapoint whose entity is gone is left out, never
    recreated (ADR 0001). A disabled entity still exists: its datapoint stays
    in the working set, and active_descriptors keeps it out of the polls.
    """
    existing = {(r.domain, r.unique_id) for r in registry_entries}
    return [d for d in catalog if entity_key(entry_id, d) in existing]


def active_descriptors(
    descriptors: list[dict], entry_id: str, registry_entries: Iterable
) -> list[dict]:
    """The descriptors whose entity exists and is not disabled.

    `registry_entries` is any iterable of entity-registry entries exposing
    `.domain`, `.unique_id`, `.config_entry_id` and `.disabled_by`. A datapoint
    is polled only when its own entity — matched by platform and unique_id and
    scoped to this config entry — is present in the registry and enabled
    (ADR 0001: no entity, no reads). An entity the user deleted has no
    registry entry, so its datapoint stops being polled; `disabled_by` is
    truthy for user, integration, device, area and config-entry disabling
    alike, so anything disabled is skipped regardless of who disabled it — HA
    would not load such an entity anyway.
    """
    enabled = {
        (r.domain, r.unique_id)
        for r in registry_entries
        if r.config_entry_id == entry_id and not r.disabled_by
    }
    return [d for d in descriptors if entity_key(entry_id, d) in enabled]


def predisable_entity_ids(
    descriptors: list[dict],
    empty: set[int],
    entry_id: str,
    registry_entries: Iterable,
    before: Iterable,
) -> list[str]:
    """The entity ids a Setup pre-disables: new entities of empty datapoints.

    `registry_entries` are the entry's entities once the platforms created
    theirs, `before` the ones that existed before that; both are iterables of
    entity-registry entries exposing `.entity_id`, `.domain`, `.unique_id` and
    `.disabled_by`. Only an entity this Setup just created is pre-disabled,
    and only while it is enabled — an existing entity's registry state is the
    user's choice and is never overridden (ADR 0004). A read error never gets
    here: `empty` holds only datapoints that read successfully and returned
    nothing.
    """
    empty_keys = {entity_key(entry_id, d) for d in descriptors if d["pid"] in empty}
    existed = {r.entity_id for r in before}
    return [
        r.entity_id
        for r in registry_entries
        if (r.domain, r.unique_id) in empty_keys
        and r.entity_id not in existed
        and not r.disabled_by
    ]


def unbacked_entity_ids(
    descriptors: list[dict], entry_id: str, registry_entries: Iterable
) -> list[str]:
    """The entity ids a sweep's catalog no longer backs.

    `registry_entries` is any iterable of entity-registry entries exposing
    `.entity_id`, `.domain` and `.unique_id`. An entity is backed only by a
    descriptor with its unique_id on its own platform: the registry keys
    entities by platform as well, so a datapoint that moved platform — an
    empty one is a text sensor, and becomes a binary sensor once it reads
    On/Off — gets a new entity and leaves the old one behind, never updated.

    Unbacked entities are reported, never removed: they may carry recorder
    history, and deleting one is the user's call (ADR 0006).
    """
    backed = {entity_key(entry_id, d) for d in descriptors}
    return [r.entity_id for r in registry_entries if (r.domain, r.unique_id) not in backed]
