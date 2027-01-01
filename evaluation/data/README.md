# Evaluation datasets

Datasets are versioned by directory. `v1/offline.json` contains deterministic
cases executed in normal CI without credentials. `v1/live.jsonl` preserves the
original credentialed model questions. `v2/live.jsonl` is the current manual
live benchmark and strengthens the required currency-tool composition.

Published benchmark results must record the dataset version and must not compare
results from different versions as if they used the same cases.

## Split shipment fixtures

`v1/shipping.json` is a standalone set of schema v2 examples. Run
`uv run pytest --no-cov tests/evaluation/test_shipping.py` offline. The tests use
the fragments and recording provider in `evaluation/shipping.py`. Each parcel
gets one label. Destinations follow first appearance, and parcels within each
destination keep their input order.

The grouping and formatting fragments both define `prepare` with different
bodies. The tests run each fragment against recorded inputs, check name
collisions during composition and pass actual results from step to step.
The `broken_print` program prints the first parcel twice. Counting jobs alone
would miss the lost label, so compare the exact calls with the recorded labels.
