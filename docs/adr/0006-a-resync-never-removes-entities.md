# A resync never removes entities

A reconfigure re-derives the catalog from the plant, and the catalog can lose
entries: a datapoint leaves the plant, or its classification moves it to another
platform (an empty datapoint is a text sensor and becomes a binary sensor once it
reads On/Off). Removing the entity that the new catalog no longer backs would
keep the registry tidy, but the entity may carry recorder history, and a sweep
has no way to tell whether the user still wants it. We decided a Setup only adds
to the entity set; nothing but the user removes from it.

## Consequences

- An unbacked entity stays in the registry, shown by Home Assistant as no longer
  provided. It is not in the catalog and is not polled. The reconfigure logs a
  warning naming each one; deleting it is the user's step.
- A datapoint that returns in a later sweep picks its old entity up again, with
  its history.
- A datapoint that changes platform gets a new entity; the old one is left
  behind unbacked, so its history is split across the two.
- A reconfigure keeps the entry's plant. Pointing an entry at another plant
  would leave every entity of the old one behind; a different plant is a new
  entry.
