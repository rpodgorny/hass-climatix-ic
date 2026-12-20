# Create empty datapoints pre-disabled, not hidden

41% of the test plant's datapoints carry no reading — unset holiday slots, empty
fault registers, placeholder schedules. The obvious move, creating no entity for
an empty datapoint, would hide it permanently: a holiday slot that gains a value
later would never appear, and the user would have no way to opt it in. We decided
to create every datapoint's entity and pre-disable the empty ones (attributed to
the integration), trading a large disabled entity list for discoverability and
one-click reversibility from the standard Home Assistant UI.

## Consequences

- Pre-disable applies only to entities a Setup just created; an existing
  entity's registry state is the user's and is never overridden.
- The entity is born disabled, through its enabled-by-default flag, rather
  than created enabled and disabled afterwards: there is no moment at which
  an empty datapoint's entity is enabled, and nothing to undo if the load
  stops halfway.
- A read error never pre-disables: a network blip cannot silently retire a live
  datapoint. Failed reads stay enabled and unknown, and polling retries them.