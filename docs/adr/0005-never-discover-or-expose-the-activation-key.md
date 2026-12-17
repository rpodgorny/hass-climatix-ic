# Never discover or expose the activation key

The plant's activation key is a license secret. We decided to exclude it from
discovery entirely — never read, so it can enter no Home Assistant state,
history, or diagnostics — by skipping any datapoint whose caption matches
"activation key" (case-insensitive) or whose id is 457, the OZW672-family
activation-key slot. The id rule is the load-bearing one: a non-English plant's
caption will not match the English blocklist, so that residual gap is accepted
and documented rather than fixed (out of scope).