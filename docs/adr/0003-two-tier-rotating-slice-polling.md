# Poll in two tiers: the overview every poll, the tree in a rotating slice

The Climatix IC server serializes value reads (~0.56 s each) and offers no bulk
endpoint, so a full-tree poll (minutes of serialized reads) cannot fit the
120 s scan interval — measured, with the dead ends recorded in `API_FINDINGS.md`.
We decided to read the whole overview tier every poll (the live controls keep
their current freshness) plus a rotating slice of 8 tree-tier datapoints,
cycling the active tree in ~52 minutes at defaults without ever exceeding the
server's serialized pace. The slice width is a single constant, and the per-poll
read set is computed fresh each poll — the seam for a future adaptive
per-datapoint cadence (out of scope here, recorded in the API findings).