"""Resource envelope (0.9.0): named caps refused before allocation.

Before 0.9.0 several small requests could allocate or compute far
beyond their input size (all measured live on 0.8.0,
``docs/resource-envelope.json``): ``exact_knapsack`` with two ops and
``budget=2_000_000`` built a DP table in 1.355s / ~191MB RSS; a
5,000-op dependency chain materialised O(n^2) closure sets (5.935s,
RSS to 588MB) and the same chain in reverse order raised a bare
``RecursionError``; ``apply_delta`` with 200,000 copy instructions
allocated a 102MB result before its length check; ``encode_delta``
rescanned a 512-byte weak+strong hash at every byte offset (60KB of
differing payload: 6.5s); the HTTP hub read an unbounded
``Content-Length`` body (a declared 100MB body blocked the handler
with no response), stored 2MB field values / 1MB op_ids / 100k-entry
``deps`` verbatim, accepted a 20,000-op batch in one request, and
dropped the connection unnamed on a missing/string/10**30
``budget_bytes`` or a 10**30 clock entry; ``list_records(-1)`` and
``ops_since(limit=-1)`` returned every row; ``train_logistic`` ran
20,000 epochs over 20 rows (1.056s) with no bound.

Every cap below is refused *by field name* before the allocation it
guards, at every door: SDK (``ResourceLimitError``), HTTP hub (400
naming the field, zero writes), CLI (exit 3), client pre-check.
Refusal messages are bounded: offending values are never echoed in
full. Caps are generous for clinic/school records on weak links;
they refuse absurd claims, not real histories.
"""
from __future__ import annotations

import json
import math
from typing import Any

# Wire / HTTP
MAX_BODY_BYTES = 1_048_576          # one HTTP request body
MAX_RESPONSE_BYTES = 33_554_432     # client-side cap on a hub reply
MAX_OPS_PER_BATCH = 10_000          # ops in one push / apply_ops call
MAX_PLAN_BYTES = 16_777_216         # bytes one sync plan may select
MAX_BUDGET_BYTES = 2 ** 31 - 1      # declared session budget ceiling

# Identity / text fields
MAX_ID_CHARS = 128                  # op_id / record_id / site_id
MAX_SITE_NAME_CHARS = 200
MAX_SITE_KIND_CHARS = 64

# Operation payload
MAX_SEQ = 2 ** 31 - 1               # (declared in 0.8.0, now shared)
MAX_FIELDS_BYTES = 262_144          # canonical JSON of one op's fields
MAX_FIELDS_KEYS = 256               # top-level field names per op
MAX_FIELD_NODES = 10_000            # values nested inside fields
MAX_FIELDS_DEPTH = 100
MAX_DEPS_ENTRIES = 1_024            # sites named in one op's deps
MAX_CREATED_AT = 2 ** 53            # exact-integer float ceiling

# Sync plan request
MAX_CLOCK_ENTRIES = 1_024           # sites in a peer clock
MAX_SEEN_OP_IDS = 10_000
MAX_REEDIT_PROBS = 10_000

# Scheduler
MAX_PENDING_OPS = 20_000
MAX_DEPS_PER_OP = 1_024
MAX_CLOSURE_ENTRIES = 2_000_000     # sum of causal-closure set sizes
MAX_COST_BYTES = 2 ** 31 - 1
MAX_KNAPSACK_ITEMS = 1_000
MAX_KNAPSACK_CELLS = 4_000_000      # (items+1) * (budget+1) DP cells

# Delta encoding
MAX_DELTA_BYTES = 1_048_576         # old / new / reconstructed payload
MAX_DELTA_INSTRUCTIONS = 100_000
MIN_BLOCK_SIZE = 16
MAX_BLOCK_SIZE = 65_536

# Hot-record model
MAX_TRAIN_ROWS = 100_000
MAX_TRAIN_EPOCHS = 10_000
MAX_TRAIN_WORK = 2_000_000          # rows * epochs
MAX_FEATURES = 64

# Store reads / gate / CLI
MAX_LIST_LIMIT = 10_000
MAX_GATE_OPS = 20_000
MAX_SCENARIO_BYTES = 16_777_216
MAX_LOADTEST_SITES = 1_000
MAX_LOADTEST_OPS_PER_SITE = 10_000
MAX_LOADTEST_TOTAL_OPS = 200_000


class ResourceLimitError(ValueError):
    """A request exceeded the resource envelope; message names the field."""


def short(value: Any) -> str:
    """Bounded repr for refusal messages (never echo a huge value)."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def check_int(name: str, value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not lo <= value <= hi:
        raise ResourceLimitError(
            f"{name} must be an integer in [{lo}, {hi}], got {short(value)}")
    return value


def check_number(name: str, value: Any, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not lo <= value <= hi:
        raise ResourceLimitError(
            f"{name} must be a finite number in [{lo}, {hi}], "
            f"got {short(value)}")
    return float(value)


def check_id(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value \
            or len(value) > MAX_ID_CHARS:
        raise ResourceLimitError(
            f"{name} must be a non-empty string of at most "
            f"{MAX_ID_CHARS} characters")
    return value


def check_text(name: str, value: Any, max_chars: int) -> str:
    if not isinstance(value, str) or len(value) > max_chars:
        raise ResourceLimitError(
            f"{name} must be a string of at most {max_chars} characters")
    return value


def validate_fields(fields: Any, where: str) -> None:
    """Bound one op's ``fields`` object before it is stored or sent.

    Iterative walk (no recursion limit to trip): JSON scalars only,
    finite floats, string keys, capped depth / node count / top-level
    keys, and a cap on the canonical serialised size so a single
    field value cannot carry megabytes through every replica.
    """
    if not isinstance(fields, dict):
        raise ResourceLimitError(f"{where} must be an object")
    if len(fields) > MAX_FIELDS_KEYS:
        raise ResourceLimitError(
            f"{where} has {len(fields)} keys, over the "
            f"{MAX_FIELDS_KEYS}-key limit")
    nodes = 0
    stack = [(fields, 0)]
    while stack:
        node, depth = stack.pop()
        nodes += 1
        if nodes > MAX_FIELD_NODES:
            raise ResourceLimitError(
                f"{where} contains over {MAX_FIELD_NODES} values")
        if depth > MAX_FIELDS_DEPTH:
            raise ResourceLimitError(
                f"{where} nested deeper than {MAX_FIELDS_DEPTH} levels")
        if isinstance(node, dict):
            for key, item in node.items():
                if not isinstance(key, str) or len(key) > MAX_ID_CHARS:
                    raise ResourceLimitError(
                        f"{where} keys must be strings of at most "
                        f"{MAX_ID_CHARS} characters")
                stack.append((item, depth + 1))
        elif isinstance(node, (list, tuple)):
            stack.extend((item, depth + 1) for item in node)
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ResourceLimitError(
                    f"{where} must contain only finite numbers, "
                    f"got {short(node)}")
        elif node is None or isinstance(node, (str, int, bool)):
            if isinstance(node, int) and not isinstance(node, bool) \
                    and abs(node) > MAX_CREATED_AT:
                raise ResourceLimitError(
                    f"{where} integers must be within "
                    f"[-{MAX_CREATED_AT}, {MAX_CREATED_AT}]")
        else:
            raise ResourceLimitError(
                f"{where} contains a non-JSON value of type "
                f"{type(node).__name__}")
    size = len(json.dumps(fields, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8"))
    if size > MAX_FIELDS_BYTES:
        raise ResourceLimitError(
            f"{where} serialises to {size} bytes, over the "
            f"{MAX_FIELDS_BYTES}-byte limit")


def validate_operation(op: Any, where: str = "operation") -> None:
    """Envelope-check a constructed Operation (SDK / store door)."""
    check_id(f"{where}.op_id", getattr(op, "op_id", None))
    check_id(f"{where}.record_id", getattr(op, "record_id", None))
    check_id(f"{where}.site_id", getattr(op, "site_id", None))
    check_int(f"{where}.seq", getattr(op, "seq", None), 1, MAX_SEQ)
    validate_fields(getattr(op, "fields", None), f"{where}.fields")
    deps = getattr(op, "deps", None)
    if not isinstance(deps, dict) or len(deps) > MAX_DEPS_ENTRIES:
        raise ResourceLimitError(
            f"{where}.deps must be an object of at most "
            f"{MAX_DEPS_ENTRIES} site entries")
    for site, seen_seq in deps.items():
        check_id(f"{where}.deps key", site)
        check_int(f"{where}.deps[{short(site)}]", seen_seq, 0, MAX_SEQ)
    check_int(f"{where}.priority", getattr(op, "priority", None), 1, 10)
    check_number(f"{where}.created_at", getattr(op, "created_at", None),
                 0, MAX_CREATED_AT)
    if not isinstance(getattr(op, "deleted", None), bool):
        raise ResourceLimitError(f"{where}.deleted must be a boolean")


def validate_clock(clock: Any, where: str = "clock") -> dict:
    if not isinstance(clock, dict) or len(clock) > MAX_CLOCK_ENTRIES:
        raise ResourceLimitError(
            f"{where} must be an object of at most "
            f"{MAX_CLOCK_ENTRIES} site entries")
    for site, seen_seq in clock.items():
        check_id(f"{where} key", site)
        check_int(f"{where}[{short(site)}]", seen_seq, 0, MAX_SEQ)
    return clock
