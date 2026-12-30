# Changelog

All notable changes follow semantic versioning. Dates are release dates;
no history is backdated.

## [0.9.0] - 2026-12-30
### Fixed
- Resource envelope: small requests could allocate or compute far
  beyond their input size (all measured live on unmodified 0.8.0).
  `exact_knapsack` with 2 ops and budget=2,000,000 built a DP table
  in 1.355s at ~191MB RSS; a 5,000-op dependency chain materialised
  O(n^2) causal-closure sets in 5.935s (RSS to 588MB) and the same
  chain reversed raised a bare RecursionError; duplicate scheduler
  op_ids silently collapsed, priority=inf gave total_value=inf and
  tau=0 a bare ZeroDivisionError. `apply_delta` with 200,000 copy
  instructions allocated a 102MB result before its length check;
  `encode_delta` rescanned a 512-byte weak+strong hash at every byte
  offset (60KB differing payload: 6.502s) and block_size=0 raised a
  bare ValueError. The HTTP hub trusted Content-Length unbounded (a
  declared 100MB body blocked the handler with no response after
  2.0s), stored 2MB field values, 1MB op_ids, 100,000-entry deps
  and a 2MB site name verbatim, accepted a 20,000-op batch in one
  request, and dropped the connection unnamed on missing, string or
  10**30 budget_bytes, a 10**30 clock entry (SQLite OverflowError)
  or a 5,000-site clock (SQLite expression-tree limit), while a
  negative budget was silently accepted. list_records(-1) and
  ops_since(limit=-1) returned every row; train_logistic ran 20
  rows x 20,000 epochs in 1.056s with no bound and empty X raised a
  bare IndexError; featurise(size=10**400) raised a bare
  OverflowError; every push loaded its site's whole seq index.
  Named MAX_* caps in the new jaryan.limits module (exported from
  the package) are now refused by field name before allocation at
  every door: SDK ResourceLimitError, HTTP 400 naming the field
  with zero writes (ops/records/sessions/sites unchanged), CLI
  exit 3, client pre-check (an oversized write consumes no seq).
  Caps: request body 1MiB (refused from the declared
  Content-Length, body never read; chunked encoding refused by
  name), response 32MiB, batch 10,000 ops (client pushes in
  bounded chunks), plan selection 16MiB, budget 2^31-1, ids 128
  chars, site name 200 / kind 64, fields 256KiB serialised / 256
  keys / 10,000 nodes / depth 100, deps and clock 1,024 entries,
  seen_op_ids and reedit_probs 10,000, pending ops 20,000, deps
  per op 1,024, closure entries 2,000,000, knapsack 1,000 items /
  4,000,000 DP cells, delta payloads 1MiB / 100,000 instructions /
  block_size 16..65,536, training 100,000 rows / 10,000 epochs /
  2,000,000 row-epochs, list limits 10,000, gate 20,000 ops /
  16MiB scenario files, loadtest 1,000 sites / 200,000 total ops.
  Causal closures are computed iteratively with the same sets
  (including cycle semantics); the delta scan indexes blocks by
  16-byte prefix and compares in C (60KB differing payload 6.502s
  -> 0.02s, identical instructions); plan deferred-set rebuild and
  whole-site seq-index load removed. Boundaries accepted and
  measured: 1,999-op chain selected in 0.56s, knapsack at exactly
  4,000,000 cells in 1.27s, 1MiB delta round-trip, HTTP body of
  exactly 1MiB accepted (200), 10,000-op batch in 0.82s, fields
  serialising to exactly 256KiB, 128-char ids, 1,024-entry
  deps/clock, epochs=10,000 within the work cap in 2.58s. Normal
  controls (plan + schedule + delta + hotness weights + record
  digests) byte-identical to 0.8.0, sha256 0d7604fe...fb6dd over
  1,926 bytes. Pre-registered bars B1-B5
  (docs/resource-envelope.json, scripts/resource_envelope_benchmark.py).
  Declared breaking changes: over-cap requests are refused instead
  of accepted (split batches; one sync plan selects at most 16MiB
  and defers the remainder to the next session); duplicate
  scheduler op_ids, unknown top-level request keys, chunked
  request bodies, out-of-range priority/hour and oversized direct
  Store.apply_ops batches are refused (the trusted local path is
  now envelope-checked); a delta copy index beyond the base is a
  named ResourceLimitError instead of a length mismatch.
  Residuals: seq_index/list_sites reads remain proportional to
  stored rows, combined in-cap maxima still cost seconds of CPU,
  ThreadingHTTPServer threads are unbounded and there is no HTTP
  rate limit; a client that keeps sending an oversized body after
  the 400 may see a reset instead of the response. Headline
  scheduler / delta / clock-coverage / identity / tombstone /
  gate / causal-stamp / op-envelope metrics unchanged, not re-run.
  49 tests.

## [0.8.0] - 2026-12-30
### Fixed
- Op envelope: the HTTP wire door validated op structure (0.4.0) but
  not its numeric envelope, so an op claiming `deps` of another site
  at seq 10^12 was accepted and its causal depth froze the record
  against a legitimate seq-5000 edit that had seen it; own seq 10^12
  and negative `deps` were accepted; `priority` accepted any integer
  (10^9 dominates the scheduler's value model, despite the documented
  1..10); `created_at` NaN/inf and NaN/inf nested in `fields` were
  accepted and stored, leaving bare NaN/Infinity tokens in the
  canonical payload that strict JSON parsers reject; and unknown op
  keys were silently dropped, so a typo'd `"priorty": 10` became the
  default priority 5 (all measured live on unmodified 0.7.0,
  including a poison op pushed over HTTP 200 overwriting the record).
  `parse_operation` now refuses by name (`MalformedOperation`, HTTP
  400, zero writes): unknown keys, seq outside [1, 2^31-1], deps
  entries outside [0, 2^31-1], priority outside [1, 10], non-finite
  or negative `created_at`, and non-finite/non-JSON values nested in
  `fields`. Client-style ops round-trip byte-identical, boundary
  values (priority 1/10, deps 0, seq 1, created_at 0) accepted, exact
  duplicates still count as duplicates. Pre-registered bars B1-B5
  (`docs/op-envelope.json`, `scripts/op_envelope_benchmark.py`).
  Declared breaking change: clients sending extra op keys or
  out-of-envelope values are now refused instead of silently
  accepted/downgraded. Residuals: bounds are sanity limits, not proof
  of causal honesty — an authenticated site can still claim large
  in-bounds deps/seq and stamp depth still trusts the claimed `deps`
  vector; direct in-process `Store`/`Operation` construction remains
  the trusted local path, not envelope-checked. Headline scheduler /
  delta / clock-coverage / identity / tombstone / gate / causal-stamp
  metrics unchanged, not re-run. 42 tests.

## [0.7.0] - 2026-12-29
### Fixed
- Causal stamp: LWW depth was `sum(deps.values()) + seq`, counting a
  busy site's own history roughly twice (seq 100 with client-style
  deps `{self: 100}` scored depth 200) while a quiet site that had
  seen all 100 writes and added one of its own scored 102 — so the
  causally-later edit lost in 198/200 swept busy->quiet cases, a
  cross-site recreate after a busy site's delete stayed deleted
  until the quiet site reached seq 50, and a three-site causal
  chain ended with the first writer's value (all measured live on
  unmodified 0.6.0). Depth is now the vector-clock sum with the
  writer's own entry counted once
  (`sum(deps[other]) + max(seq, deps[own])`), which also makes the
  stamp invariant to whether `deps` carries the own entry as `seq`
  (client style) or `seq - 1`. Causal edit now wins 200/200,
  recreate resurrects at seq 1, chain ends with the last writer;
  same-site delete/recreate, latest-delete and concurrent-order
  controls unchanged. Pre-registered bars B1-B5
  (`docs/causal-stamp.json`, `scripts/causal_stamp_benchmark.py`).
  Declared breaking change: stamp depths of existing ops change
  (client-style ops drop by their `seq`), so re-materialising a
  pre-0.7.0 log can flip winners that the double count had decided
  and record digests change accordingly; concurrent writes still
  resolve by causal depth then site tie-break (a busy site wins
  concurrent edits, by design), and depth still trusts the claimed
  `deps` vector of an authenticated site. Headline scheduler /
  delta / clock-coverage / identity / tombstone / gate metrics
  unchanged, not re-run. 38 tests.

## [0.6.0] - 2026-12-27
### Added
- CI sync-schedule gate: `jaryan gate --baseline --candidate` schedules
  both scenarios (workload + scheduler config) with the same JARYAN
  scheduler and fails (exit 1, violations named) when delivered value
  drops >2%, worst-site value coverage drops >2pp, or high-priority
  (>=8) coverage drops >2pp (all configurable; `--format json`;
  uninterpretable scenario refused by name, exit 3). Delivered value
  is scored with the full value model even when a candidate disables
  staleness/re-edit terms. Composite `action.yml`; CI runs the shipped
  action on a passing pair and asserts a regressed pair (fairness floor
  removed: total value 177.5 -> 207.2 while clinic/high-priority
  coverage collapse to 0%) fails. Before: no gate subcommand, no
  action, `jaryan demo` exited 0 regardless (measured live on 0.5.0).
  Benchmark: `scripts/ci_gate_benchmark.py`, `docs/ci-gate.json`,
  fixtures `examples/ci-gate/`. Policy gate over scheduled value;
  headline benchmark unchanged, not re-run. 35 tests.

## [0.5.0] - 2026-12-26
### Fixed
- Tombstone register: deletion was a one-way latch — only
  `deleted=True` ops touched the `__deleted__` register and
  `deleted` was never unset, so a record deleted then recreated by a
  later write stayed deleted forever, and an older/concurrent delete
  arriving after a newer write still killed the record; `plan_sync`
  compaction compounded it with `deleted=any(group)` on the survivor
  (all measured live on unmodified 0.4.0). Deletion is now an LWW
  register like every field: every op votes `deleted=op.deleted` at
  its stamp, maximum stamp wins, and the compaction survivor carries
  the max-stamp op's value. Delete-then-recreate ends
  `deleted=False` with the new values in every delivery order;
  latest-delete still deletes; concurrent delete-vs-write is decided
  by the total stamp order (declared). Pre-registered bars B1-B5
  (`docs/tombstone-register.json`,
  `scripts/tombstone_benchmark.py`). Headline scheduler / delta /
  clock-coverage / identity metrics unchanged, not re-run. 32 tests.

## [0.4.0] - 2026-12-25
### Fixed
- Identity contract: `POST /ops` authenticated a site token but never
  bound `op.site_id` to it, so one site could push ops claiming
  another site with arbitrary `seq` (measured live on 0.3.0:
  impersonation accepted, victim clock poisoned to seq 9999);
  same-`op_id`/different-payload pushes were silently counted as
  duplicates; two `op_id`s could share one `(site_id, seq)` with
  `seq_index` hiding one; re-registering a site left old tokens
  valid; a malformed op dropped the connection unnamed. Now a site
  actor may only push its own ops (`OpIdentityError`, HTTP 403),
  conflicts refuse by name (`OpConflictError`, HTTP 409) with the
  whole batch validated before any write (zero partial writes),
  re-registration revokes prior tokens (rotation, audit-logged),
  and malformed ops return HTTP 400 naming the problem. Admin is
  exempt from identity binding, not from conflict checks; direct
  `Store` callers without an actor remain a trusted local path
  (identity-exempt, conflict-checked — declared residual).
  Own-site, exact-duplicate and admin-import controls unchanged.
  Pre-registered scenarios B1–B8, all bars tripped on legacy and
  hold after (`docs/identity-contract.json`,
  `scripts/identity_contract_benchmark.py`). Headline scheduler /
  delta / clock-coverage metrics unchanged, not re-run. 29 tests.

## [0.3.0] - 2026-12-24
### Fixed
- Clock coverage: budgeted pull selection is non-contiguous, but the
  client merged every pulled seq into its vector clock, so deferred ops
  below a selected seq were never offered again. The hub now returns a
  contiguous `covered_clock` plus `compacted_op_ids`; the client merges
  only coverage and reports pulled ops above it as persisted
  `seen_op_ids` exceptions. Compaction survivors now actually carry the
  field-level LWW merge of their record's pending ops (charged at merged
  wire cost, survivor chosen by causal stamp not wall-clock age).
  Measured on the 7,322-edit arwiki replay at 30 KB/session: legacy
  protocol left 6,239 ops unreachable and 2,641/3,213 records differing
  from the hub; fixed protocol 0 unreachable, 0 differing, 0 duplicate
  bytes (`docs/clock-coverage.json`,
  `scripts/clock_coverage_benchmark.py`). 20 tests.

## [0.2.0] - 2026-12-23
### Fixed
- Delta integrity: deltas now carry SHA-256 digests of their exact base
  and result; applying one to a stale/diverged base raises
  `DeltaBaseMismatch` instead of silently corrupting the record
  (measured 121/250 silent corruptions before, 0/250 after, on 250 real
  Arabic revision pairs; `docs/delta-integrity.json`). Tampered literals
  raise `DeltaCorrupt`. Overhead 128 B/delta; byte saving 91.6% incl.
  digests. 17 tests.

## [0.1.0] - 2026-12-20
### Added
- JARYAN scheduler: superseded-version compaction, causal closure,
  staleness decay, ML re-edit discount, per-site fairness floor, local repair.
- Hot-record logistic model trained from scratch; Arabic Wikipedia benchmark
  (AUC 0.715 vs 0.659 recency heuristic).
- Arabic-aware delta encoding (rsync-style blocks + cosmetic-edit detection);
  91.8% byte saving on 250 real Arabic revision pairs.
- Hub: HTTP API, SQLite store with migrations, site tokens/roles, audit log,
  sync-session metrics, Arabic RTL operations console.
- Site client SDK with offline queue; CLI (init/serve/demo/loadtest).
- Docker/compose self-host; CI on Python 3.10-3.12; 15 tests.
