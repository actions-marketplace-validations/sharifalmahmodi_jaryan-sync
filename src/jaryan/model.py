"""Core data model: records, operations, vector clocks, field-level merge.

Jaryan replicates *records* (a clinic visit, a school enrolment, a stock
count) between sites that may be offline for days.  Every mutation is an
immutable :class:`Operation` carrying a vector clock, so any two replicas
that have seen the same set of operations converge to the same state
regardless of delivery order or duplication.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def content_hash(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


class VectorClock:
    """A sparse vector clock: site_id -> highest sequence seen."""

    def __init__(self, entries: Optional[Dict[str, int]] = None):
        self.entries: Dict[str, int] = dict(entries or {})

    def tick(self, site: str) -> int:
        self.entries[site] = self.entries.get(site, 0) + 1
        return self.entries[site]

    def merge(self, other: "VectorClock") -> None:
        for site, seq in other.entries.items():
            if seq > self.entries.get(site, 0):
                self.entries[site] = seq

    def dominates(self, other: "VectorClock") -> bool:
        return all(self.entries.get(s, 0) >= v for s, v in other.entries.items())

    def concurrent_with(self, other: "VectorClock") -> bool:
        return not self.dominates(other) and not other.dominates(self)

    def to_dict(self) -> Dict[str, int]:
        return dict(self.entries)

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, int]]) -> "VectorClock":
        return cls(d or {})

    def __eq__(self, other):
        return isinstance(other, VectorClock) and self.entries == other.entries

    def __repr__(self):
        return f"VectorClock({self.entries!r})"


@dataclass
class Operation:
    """One immutable mutation to one record.

    ``fields`` holds only the changed fields (field-level delta).  ``deps``
    is the vector clock of everything the writer had seen, which makes the
    causal-closure requirement explicit for the scheduler.  ``deps`` may
    carry the writer's own entry either as ``seq`` (JaryanClient style:
    the full clock after ticking) or as ``seq - 1`` / absent; the merge
    stamp counts the writer's own history once either way (0.7.0).
    """
    op_id: str
    record_id: str
    site_id: str
    seq: int
    fields: Dict[str, Any]
    deps: Dict[str, int] = field(default_factory=dict)
    priority: int = 5            # 1 (low) .. 10 (life-critical), set by the app
    created_at: float = field(default_factory=time.time)
    deleted: bool = False

    @property
    def wire_bytes(self) -> int:
        return len(canonical_json(self.to_dict()))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Operation":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})

    @classmethod
    def new(cls, record_id: str, site_id: str, seq: int,
            fields: Dict[str, Any], deps: Optional[Dict[str, int]] = None,
            priority: int = 5, deleted: bool = False) -> "Operation":
        return cls(op_id=uuid.uuid4().hex, record_id=record_id, site_id=site_id,
                   seq=seq, fields=fields, deps=deps or {}, priority=priority,
                   deleted=deleted)


@dataclass
class FieldState:
    value: Any
    stamp: tuple          # (lamport-ish counter, site_id) - total order tie-break
    op_id: str


class RecordState:
    """Materialised view of one record after applying operations.

    Merge rule: per-field last-writer-wins ordered by (causal depth,
    site_id), where causal depth is the vector-clock sum with the
    writer's own entry counted once (0.7.0).  Because the stamp is a
    total order and merge keeps the maximum, merge is commutative,
    associative and idempotent - the three properties that make
    offline convergence safe.
    """

    def __init__(self, record_id: str):
        self.record_id = record_id
        self.fields: Dict[str, FieldState] = {}
        self.deleted = False
        self.clock = VectorClock()

    @staticmethod
    def _stamp(op: Operation) -> tuple:
        # Causal depth first (an op that saw more history wins), then a
        # deterministic site tie-break so concurrent writes converge.
        # Depth is the vector-clock sum with the writer's own entry
        # counted once (0.7.0): sum of the other sites' entries plus
        # max(seq, deps[own]). Before 0.7.0 depth was
        # sum(deps.values()) + seq, which counted a busy site's own
        # history roughly twice (seq 100, deps {self: 100} -> 200)
        # while a quiet site that had seen all 100 writes and added
        # one of its own scored 102 — so the causally-later edit lost
        # LWW in 198/200 swept cases and a cross-site recreate after
        # a busy site's delete stayed deleted until the quiet site
        # reached seq 50 (measured live on 0.6.0,
        # docs/causal-stamp.json). Counting the own entry once also
        # makes the stamp invariant to whether deps carries the
        # writer's own entry as seq (client style) or seq - 1.
        depth = (sum(v for site, v in op.deps.items()
                     if site != op.site_id)
                 + max(op.seq, op.deps.get(op.site_id, 0)))
        return (depth, op.site_id, op.op_id)

    def apply(self, op: Operation) -> bool:
        """Apply one operation; returns True if visible state changed."""
        changed = False
        stamp = self._stamp(op)
        # Tombstone register (0.5.0): deletion is an LWW field like any
        # other — every op votes deleted=op.deleted at its stamp and
        # the maximum stamp wins. Before 0.5.0 only deleted=True ops
        # touched the register and self.deleted was a one-way latch:
        # a record deleted then recreated by a later write stayed
        # deleted forever, and an older delete arriving after a newer
        # write still killed the record (measured live on 0.4.0,
        # docs/tombstone-register.json). A write that causally follows
        # a delete therefore resurrects the record; a concurrent
        # delete-vs-write is decided by the same total stamp order as
        # every field, so all delivery orders converge.
        cur = self.fields.get("__deleted__")
        if cur is None or stamp > cur.stamp:
            if cur is None or cur.value != op.deleted:
                changed = True
            self.fields["__deleted__"] = FieldState(op.deleted, stamp,
                                                    op.op_id)
            self.deleted = op.deleted
        for name, value in op.fields.items():
            cur = self.fields.get(name)
            if cur is None or stamp > cur.stamp:
                self.fields[name] = FieldState(value, stamp, op.op_id)
                changed = True
        self.clock.merge(VectorClock(op.deps))
        self.clock.merge(VectorClock({op.site_id: op.seq}))
        return changed

    def values(self) -> Dict[str, Any]:
        return {k: v.value for k, v in self.fields.items()
                if not k.startswith("__")}

    def digest(self) -> str:
        return content_hash({"id": self.record_id, "deleted": self.deleted,
                             "values": self.values()})


def materialise(ops: Iterable[Operation]) -> Dict[str, RecordState]:
    states: Dict[str, RecordState] = {}
    for op in ops:
        st = states.get(op.record_id)
        if st is None:
            st = states[op.record_id] = RecordState(op.record_id)
        st.apply(op)
    return states
