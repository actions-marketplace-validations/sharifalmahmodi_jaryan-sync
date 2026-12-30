# Jaryan جريان — bandwidth-budgeted offline-first record sync

**When the link opens for four minutes, which records cross first?**
Jaryan is a self-hosted sync platform for clinics, schools and NGOs where
connectivity is weak, expensive or intermittent. Every sync session has a
**hard byte budget**, and the **JARYAN algorithm** (Joint Allocation under
Re-edit Yield, Age and Need, by Sharif Ahmed Mohammed Musaed AL-MAHMODI)
decides which pending operations cross *now* — compacting superseded
versions, respecting causal dependencies, discounting records likely to be
edited again soon, and guaranteeing every small site a fair share so a large
hospital's backlog never starves a rural clinic.

![CI](https://github.com/sharifalmahmodi/jaryan-sync/actions/workflows/ci.yml/badge.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Zero dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen)

## Measured on real data (Arabic Wikipedia human edits, Dec 2026)

7,322 human edits, 3,213 records, replayed as budgeted sync sessions.
Delivered value is measured from the data itself: an edit still current
24h later counts 1, a superseded edit 0.05. Full method and ablations in
[docs/benchmarks.md](docs/benchmarks.md); rerun with `scripts/benchmark.py`.

| Strategy | Value @25% budget | Value @10% budget | Wasted bytes @10% |
|---|---:|---:|---:|
| FIFO (arrival order) | 379 | 151 | 63% |
| Greedy value density | 573 | 441 | 90% |
| **JARYAN** | **685** | **656** | **42%** |

- Hot-record model (will this record be edited again within 6h?):
  **AUC 0.715**, vs 0.659 recency heuristic, 0.675 burst heuristic.
- Arabic-aware delta encoding on 250 real consecutive revision texts:
  **91.6% fewer bytes** than full payload (including integrity digests);
  2.8% of edits are cosmetic-only (tatweel/diacritics/alef variants) and
  deferrable.
- Delta integrity (0.2.0): every delta is bound to its exact base and
  result by SHA-256. Applying a delta to a stale/diverged replica copy
  raised `DeltaBaseMismatch` in **250/250** wrong-base trials on the same
  250 real pairs; before this binding **121/250 (48.4%) silently produced
  a corrupted record** of the right length. Overhead 128 B/delta
  (`docs/delta-integrity.json`, rerunnable script).
- Clock coverage (0.3.0): budgeted selection is non-contiguous, so the
  hub returns a contiguous `covered_clock` and the client merges only
  that (pulled ops above coverage are `seen_op_ids` exceptions);
  compaction survivors carry the field-level merge of their record's
  pending ops. On the same 7,322-edit replay at 30 KB/session the old
  protocol left **6,239 ops unreachable** and **2,641/3,213 records**
  differing from the hub; the fixed protocol leaves **0 / 0** with zero
  duplicate bytes (`docs/clock-coverage.json`).
- Identity contract (0.4.0): a site token may only push its own
  site's ops, and op-identity conflicts refuse by name. Measured on
  pre-registered scenarios, first live on the 0.3.0 hub: an
  impersonating push was **accepted and poisoned the victim site's
  clock to seq 9999**; a same-`op_id`/different-payload push was
  silently counted as a duplicate; two `op_id`s shared one
  `(site_id, seq)`; an old token stayed valid after site
  re-register; a malformed op dropped the connection unnamed.
  After: **403 `OpIdentityError`** / **409 `OpConflictError`** with
  the whole batch validated before any write (zero partial writes),
  old token **401** after rotation, malformed op **400** naming the
  missing fields; own-site, exact-duplicate and admin-import
  controls unchanged (`docs/identity-contract.json`, rerunnable
  script). Declared residual: direct `Store` callers without an
  actor (CLI/demo/benchmarks) are a trusted local path —
  identity-exempt, still conflict-checked. The headline scheduler,
  delta and clock-coverage metrics above are **unchanged and were
  not re-run** in 0.4.0.
- Tombstone register (0.5.0): deletion was a one-way latch — a record
  deleted then recreated by a later write stayed **deleted forever**,
  and an older delete arriving after a newer write still killed it
  (measured live on 0.4.0; compaction also propagated a superseded
  delete via `any(group)`). Deletion is now an LWW register like
  every field: every op votes at its stamp, maximum stamp wins, so
  recreate resurrects in every delivery order and latest-delete
  still deletes (`docs/tombstone-register.json`, rerunnable script).
  The headline scheduler, delta, clock-coverage and identity metrics
  above are **unchanged and were not re-run** in 0.5.0.
- CI sync-schedule gate (0.6.0): `jaryan gate --baseline day.json
  --candidate day-v2.json` schedules both scenarios (pending-op workload
  + scheduler config) and fails (exit 1, violations named) when
  delivered value drops more than 2%, worst-site value coverage drops
  more than 2pp, or high-priority (\u22658) coverage drops more than 2pp —
  so removing the fairness floor cannot silently starve a rural clinic
  in a pipeline, even when total value rises (on the shipped fixture it
  rises 177.5 \u2192 207.2 while clinic-taiz and high-priority coverage
  collapse to 0%; the gate fails it by name). Before, there was no gate
  subcommand and no GitHub Action: `jaryan demo` exited 0 regardless of
  configuration (measured live on 0.5.0). A composite `action.yml`
  ships the same gate for CI (this repo's own workflow runs it on a
  passing pair and asserts the regressed pair fails); not listed on
  the Marketplace. Policy gate over scheduled (modelled) value,
  thresholds operator choice; 35 tests; headline table unchanged,
  declared not re-run ([docs/ci-gate.json](docs/ci-gate.json),
  `scripts/ci_gate_benchmark.py`, fixtures in `examples/ci-gate/`).

  ![CI gate failing a fairness-removal regression](docs/screenshots/08-ci-gate.png)
- Causal stamp (0.7.0): LWW depth was `sum(deps) + seq`, counting a
  busy site's own history roughly twice — a quiet clinic that had
  seen a busy hospital's seq-100 write and edited the same record
  causally afterwards still lost, in **198/200** swept cases
  (measured live on 0.6.0); a cross-site recreate after a busy
  site's delete stayed deleted until the quiet site reached seq 50.
  Depth is now the vector-clock sum with the writer's own entry
  counted once, invariant to whether `deps` carries the own entry
  as `seq` or `seq - 1`: causal edit wins **200/200**, recreate
  resurrects at seq 1, same-site/latest-delete/concurrent controls
  unchanged (`docs/causal-stamp.json`,
  `scripts/causal_stamp_benchmark.py`). Declared breaking change:
  existing ops' stamp depths drop (client-style by their `seq`), so
  re-materialising a pre-0.7.0 log can flip winners the double count
  had decided; concurrent writes still resolve by depth then site
  tie-break, and depth still trusts an authenticated site's claimed
  `deps`. Headline metrics above unchanged, **not re-run** in 0.7.0;
  38 tests. Screenshot below is a PIL rendering of the real
  benchmark output, labelled as such.

  ![Causal-stamp benchmark output (PIL rendering of real output)](docs/screenshots/09-causal-stamp.png)
- Op envelope (0.8.0): the wire door checked op structure but not its
  numeric envelope — an op claiming `deps` at seq 10^12 was accepted
  and froze its record against a legitimate seq-5000 edit, `priority`
  accepted 10^9 despite the documented 1..10, NaN nested in `fields`
  was stored as a bare `NaN` token strict JSON parsers reject, and a
  typo'd `"priorty": 10` silently became priority 5 (all measured
  live on 0.7.0, poison op included over HTTP). Out-of-envelope ops
  are now refused by name (`MalformedOperation`, HTTP 400, zero
  writes): unknown keys, seq/deps beyond 2^31-1, priority outside
  1..10, non-finite `created_at` or `fields` values. Client-style
  ops round-trip byte-identical; duplicates still count as
  duplicates (`docs/op-envelope.json`,
  `scripts/op_envelope_benchmark.py`). Declared breaking change:
  extra op keys are refused, not dropped. Bounds are sanity limits,
  not proof of causal honesty — in-bounds claimed `deps` are still
  trusted. Headline metrics above unchanged, **not re-run** in
  0.8.0; 42 tests. Screenshot below is a PIL rendering of the real
  benchmark output, labelled as such.

  ![Op-envelope benchmark output (PIL rendering of real output)](docs/screenshots/10-op-envelope.png)
- Resource envelope (0.9.0): small requests could allocate or
  compute far beyond their size — `exact_knapsack` with 2 ops and
  `budget=2,000,000` built a DP table in 1.355s/~191MB, a 5,000-op
  dependency chain materialised O(n^2) closure sets (5.935s, RSS to
  588MB; reversed order a bare `RecursionError`), a delta of 200,000
  copy instructions allocated 102MB before its length check,
  `encode_delta` rescanned a 512-byte hash at every byte offset
  (60KB differing payload: 6.502s), the hub read an unbounded
  `Content-Length` body (a declared 100MB body blocked the handler
  with no response), stored 2MB field values / 1MB op_ids /
  100k-entry `deps` verbatim, accepted a 20,000-op batch, and
  dropped the connection unnamed on missing/string/negative/10^30
  `budget_bytes` or clock entries; `list_records(-1)` returned
  every row and `train_logistic` ran 20,000 epochs unbounded (all
  measured live on 0.8.0). Named `MAX_*` caps (`jaryan.limits`,
  exported) are now refused **by field name before allocation** at
  every door — SDK `ResourceLimitError`, HTTP 400 with zero writes,
  CLI exit 3, client pre-check: body 1MiB, batch 10,000 ops, plan
  selection 16MiB, ids 128 chars, fields 256KiB/256 keys/10,000
  nodes, deps/clock 1,024 entries, seen/reedit 10,000, pending
  20,000 ops, closure entries 2M, knapsack 4M DP cells, delta
  payloads 1MiB, training 2M row-epochs, list limits 10,000.
  Closures are iterative, the delta scan indexes block prefixes
  (60KB differing payload: 6.502s -> 0.02s, identical instructions),
  and a 1-op push no longer loads its site's whole seq index.
  Boundaries accepted and measured (1,999-op chain 0.56s, 4M-cell
  knapsack 1.27s, 1MiB delta round-trip, body of exactly 1MiB,
  10,000-op batch 0.82s); normal controls byte-identical to 0.8.0
  (sha256 `0d7604fe...fb6dd`). Declared breaking changes: over-cap
  requests are refused instead of accepted (split batches/imports;
  one plan selects at most 16MiB and defers the rest), duplicate
  scheduler op_ids and unknown top-level request keys are refused,
  direct `Store.apply_ops` is now envelope-checked too, and
  `hour`/`priority` outside their documented ranges are refused.
  Residuals: `seq_index`/`list_sites` reads stay proportional to
  stored rows, combined in-cap maxima still cost seconds, and
  there is no HTTP rate limit. Headline metrics above unchanged,
  **not re-run** in 0.9.0; 49 tests. Screenshot below is a PIL
  rendering of the real benchmark output, labelled as such.

  ![Resource-envelope benchmark output (PIL rendering of real output)](docs/screenshots/11-resource-envelope.png)
- Load: 50 sites × 1,000 queued ops, 64 KB session budgets —
  **4,696 ops/s** end-to-end on one laptop core, median sync 174 ms.

Honest limits: Wikipedia editing is a proxy workload, not clinic data; the
re-edit and staleness terms were ≈neutral beyond compaction in this proxy
(ablations printed, not hidden). See [docs/benchmarks.md](docs/benchmarks.md).

## Why this exists

ITU (Facts and Figures 2024): **2.6 billion people are offline**, 1.8B of
them rural; only 27% of people in low-income countries use the internet.
DHIS2 serves ministries in 75+ countries and its own offline guidance
includes physically carrying devices to a district office to sync. Existing
engines (CouchDB/PouchDB, RxDB, Automerge, DHIS2/ODK queues) assume
everything pending eventually crosses, in arrival or priority order. None
treats the session byte budget as a first-class input, predicts re-edits to
avoid wasting bytes on soon-superseded versions, or ships an Arabic-first
self-hosted hub. That combination is Jaryan's gap — documented against
prior art in [docs/prior-art-and-market.md](docs/prior-art-and-market.md).

## The system (not a library demo)

```
clinic app ──► JaryanClient (offline queue, local JARYAN)
                    │  budgeted session (push + pull)
                    ▼
              Hub (HTTP API) ──► JARYAN planner ──► SQLite store
                    │                                  │ ops log, records,
              Arabic RTL console                       │ sites, tokens,
              /console  /metrics                       │ audit, sessions
```

- **Convergence**: field-level last-writer-wins with causal stamps —
  commutative, associative, idempotent; any delivery order converges
  (property-tested with duplicates and shuffles).
- **Auth**: per-site bearer tokens (SHA-256 hashed at rest), admin role,
  audit log of pushes and site registrations. A site token may only
  push its own site's ops (0.4.0 identity contract); re-registering a
  site revokes its prior tokens.
- **Observability**: sync-session ledger (budget, sent, deferred, value),
  `/metrics`, Arabic RTL operations console.
- **Self-host**: one SQLite file; `docker compose up` or plain
  `pip install . && jaryan serve`. Zero runtime dependencies.
- **Client SDK**: offline queue that only clears on hub acknowledgement;
  the site runs JARYAN locally for its push leg too.

## Quick start

```bash
pip install .
jaryan init --db jaryan.db          # prints the admin token once
jaryan serve --db jaryan.db         # hub + console on :8790
jaryan demo --budget 6000           # two clinics + a school, one short window
jaryan loadtest --sites 50 --ops-per-site 1000
```

```python
from jaryan.client import JaryanClient
client = JaryanClient("clinic-taiz", "https://hub.example.org", token)
client.write("visit-1042", {"patient": "…", "vaccine": "BCG"}, priority=9)
# ... days offline ...
result = client.sync(budget_bytes=64_000)   # the link we actually have
```

## Screenshots (real running system)

![Field demo: budgeted sync](docs/screenshots/demo.png)
![Load test: 50 sites](docs/screenshots/loadtest.png)
![Benchmark results](docs/screenshots/benchmark.png)
![Delta integrity benchmark output](docs/screenshots/04-delta-integrity.png)
![Clock coverage benchmark output](docs/screenshots/05-clock-coverage.png)
![Identity contract benchmark output](docs/screenshots/06-identity-contract.png)
![Tombstone register benchmark output](docs/screenshots/07-tombstone-register.png)

## Algorithm provenance

| Component | Source | What changed |
|---|---|---|
| Block delta encoding | rsync (Tridgell & Mackerras 1996), adapted | Field-aware blocking, Arabic cosmetic-edit suppression, small-payload path; before/after measured |
| Field-level LWW merge | CRDT literature, adapted | Causal-depth stamps + deterministic site tie-break for record (not text) semantics |
| Logistic regression | Standard, implemented from scratch | Class-balanced, interpretable coefficients, runs anywhere |
| **JARYAN scheduling** | **Original, Sharif Al-Mahmodi (2026)** | Compaction + causal closure + staleness + re-edit discount + fairness floor under a hard byte budget |

Full formulation, complexity, ablation and defense notes:
[docs/algorithms.md](docs/algorithms.md).

## Documentation

[Architecture](docs/architecture.md) ·
[Algorithms](docs/algorithms.md) ·
[Benchmarks](docs/benchmarks.md) ·
[Prior art & market](docs/prior-art-and-market.md) ·
[Operations & safety](docs/operations-and-safety.md) ·
[Scorecard & harsh-judge review](docs/scorecard-and-harsh-judge.md)

## License & disclosure

MIT. Built by Sharif Ahmed Mohammed Musaed AL-MAHMODI with AI assistance;
all measurements above are from the rerunnable benchmark in this repo.
Arabic Wikipedia content is CC BY-SA; benchmark data is fetched, not bundled.
