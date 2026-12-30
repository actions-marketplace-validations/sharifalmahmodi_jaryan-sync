"""Jaryan (جريان) - bandwidth-budgeted offline-first record sync.

Public API: the JARYAN scheduler, delta encoding, hot-record model,
SQLite store, HTTP hub and site client SDK.  Zero runtime dependencies.
"""
from .delta import (DeltaBaseMismatch, DeltaCorrupt, apply_delta,
                    encode_delta, is_cosmetic_edit, normalize_arabic)
from .hotness import HotnessModel, featurise, train_logistic
from .limits import (MAX_BODY_BYTES, MAX_BUDGET_BYTES, MAX_CLOSURE_ENTRIES,
                     MAX_CLOCK_ENTRIES, MAX_DELTA_BYTES, MAX_DEPS_ENTRIES,
                     MAX_FIELDS_BYTES, MAX_ID_CHARS, MAX_KNAPSACK_CELLS,
                     MAX_LIST_LIMIT, MAX_OPS_PER_BATCH, MAX_PENDING_OPS,
                     MAX_PLAN_BYTES, MAX_SEEN_OP_IDS, ResourceLimitError)
from .model import Operation, RecordState, VectorClock, materialise
from .scheduler import PendingOp, Schedule, jaryan_schedule
from .store import OpConflictError, OpIdentityError, Store

__version__ = "0.9.0"
__all__ = [
    "encode_delta", "apply_delta", "is_cosmetic_edit", "normalize_arabic",
    "DeltaBaseMismatch", "DeltaCorrupt",
    "HotnessModel", "featurise", "train_logistic",
    "Operation", "RecordState", "VectorClock", "materialise",
    "PendingOp", "Schedule", "jaryan_schedule", "Store",
    "OpIdentityError", "OpConflictError", "ResourceLimitError",
    "MAX_BODY_BYTES", "MAX_BUDGET_BYTES", "MAX_CLOSURE_ENTRIES",
    "MAX_CLOCK_ENTRIES", "MAX_DELTA_BYTES", "MAX_DEPS_ENTRIES",
    "MAX_FIELDS_BYTES", "MAX_ID_CHARS", "MAX_KNAPSACK_CELLS",
    "MAX_LIST_LIMIT", "MAX_OPS_PER_BATCH", "MAX_PENDING_OPS",
    "MAX_PLAN_BYTES", "MAX_SEEN_OP_IDS", "__version__",
]
