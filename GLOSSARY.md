# Climatix IC

A Home Assistant integration for Climatix IC heating plants. It signs in headlessly
(Azure B2C plus TOTP), discovers the plant's datapoints and exposes them as entities.

## Language

**TOTP secret**:
The base32 string that identifies the second factor behind a Climatix IC login. Its
display form may vary — casing, grouping, padding — that is formatting, not value;
the value itself is fixed.
_Avoid_: setup key (authenticator-app jargon); TOTP code (the 6-digit output — a
different thing, never entered into the integration).

**Datapoint**:
One item in a plant's object dictionary — a single measurement or setting: a
temperature, a pump state, a setpoint, a schedule slot. Identified by its
PlantItemId (pid), unique plant-wide. Has a caption (display name — captions
repeat across a plant; pids do not), an optional unit, and a value.
_Avoid_: data point (two words); channel, tag (SCADA jargon).

**Device tree**:
The plant's full hierarchical inventory of datapoints — every datapoint the
plant knows about, organized by controller and function. The tree is the
inventory; the overview page is a curated view onto part of it.

**Overview page**:
The laid-out page of datapoints the Climatix IC web app opens first for a plant.
A curated, plant-specific subset of the device tree — what a human glances at.
Which datapoints sit on it is a property of the plant's webserver setup, not of
the heating install: an empty overview page says nothing about the plant.

**Sweep**:
One read pass over a set of datapoints, fetching each one's current value.

**Empty datapoint**:
A datapoint the plant returns no reading for. Distinct from a fault —
"Device fault" is the plant reporting that a sensor is unreachable, which is a
report, not an absence — and distinct from zero, which is a value. Emptiness
is a property of the moment, not of the datapoint: a holiday date is empty
until a holiday is scheduled.

**Pre-disable**:
Bringing an entity into existence already disabled, attributed to the
integration, so it is neither polled nor shown by default. A default, not a
verdict: the user can re-enable it at any time, and a pre-disabled datapoint
may carry a value later.

**Controller**:
A physical unit of the installation — a cascade controller, a boiler
controller, a cloud gateway — owning one branch of the device tree. The
device tree's top level is the controllers.
_Avoid_: device (for the physical installation; here "device" names the Home
Assistant registry object that represents a controller).

**Setup**:
The user-driven config flow — initial setup or reconfigure — that provisions
the integration against the plant. The only moment the integration adds to
the entity set.

**Startup**:
The automatic loading of an already-existing entry — on Home Assistant start
or on an entry reload. Feeds values to existing entities; never changes the
entity set.

**Catalog**:
The datapoint list a Setup wrote from a sweep — the authority for what the
integration exposes until the next Setup.

**Resync**:
Re-deriving the catalog from the plant. Happens only inside a Setup
(reconfigure), never at Startup. Always of the entry's own plant.

**Entity set**:
The entities the integration exposes for a plant. Only Setup adds to it;
nothing but the user removes from it.

**Unbacked entity**:
An entity the catalog no longer has a datapoint for — the datapoint left the
plant, or now belongs to another kind of entity. It keeps its history and
receives no values; removing it is the user's step.
