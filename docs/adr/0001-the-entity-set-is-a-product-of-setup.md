# The entity set is a product of Setup

Entities and devices could once appear uninvited: an entry with no catalog
re-swept the plant at Startup, and every Setup filled registry gaps — so an
integration update, a Setup that crashed before persisting, or a user-deleted
entity could each make entities reappear on their own. We decided the entity
set is a product of **Setup** (the initial config flow or a reconfigure — the
only flows that sweep the plant and write the catalog), and that **Startup**
(Home Assistant start, entry reload) only reads it: a catalog datapoint whose
entity is missing is skipped, never recreated, and not polled, and an entry with
no catalog fails Startup pointing at reconfigure. Filling gaps at Startup, or
creating entities only when none exist, was rejected — either lets the plant or
a crash decide the entity set.

## Consequences

- No self-healing: recovering a Setup that crashed before persisting the
  catalog, or a lost registry, means an explicit reconfigure (~6-minute sweep).
- A reconfigure resurrects entities the user deleted (the resync is explicit);
  while an entity is gone, its datapoint is not polled.
- A Setup only adds entities; it never removes one (ADR 0006).