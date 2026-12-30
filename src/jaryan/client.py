"""Site client SDK: offline queue + budgeted sync.

A clinic app writes records locally all day with no network.  When a link
appears, ``sync(budget_bytes)`` pushes what JARYAN selects for that budget
and pulls what the hub selects for the return budget.  Nothing is lost if
the link drops mid-session: operations are idempotent and the local queue
only clears on hub acknowledgement.
"""
from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from typing import Any, Dict, Optional

from .limits import (MAX_BODY_BYTES, MAX_BUDGET_BYTES, MAX_OPS_PER_BATCH,
                     MAX_RESPONSE_BYTES, MAX_SEEN_OP_IDS,
                     ResourceLimitError, check_id, check_int,
                     validate_fields)
from .model import Operation, VectorClock
from .scheduler import PendingOp, jaryan_schedule


class JaryanClient:
    def __init__(self, site_id: str, hub_url: str, token: str,
                 queue_path: str = ":memory:"):
        check_id("site_id", site_id)
        self.site_id = site_id
        self.hub_url = hub_url.rstrip("/")
        self.token = token
        self.clock = VectorClock()
        self.db = sqlite3.connect(queue_path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS queue(op_id TEXT PRIMARY KEY, payload TEXT, acked INTEGER DEFAULT 0)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        row = self.db.execute("SELECT v FROM meta WHERE k='clock'").fetchone()
        if row:
            self.clock = VectorClock.from_dict(json.loads(row[0]))
        # Seen exceptions: pulled ops above contiguous clock coverage,
        # op_id -> [site_id, seq]. Reported to the hub so they are not
        # re-sent while a deferred op below them is still outstanding.
        self.seen = {}
        row = self.db.execute(
            "SELECT v FROM meta WHERE k='seen_op_ids'").fetchone()
        if row:
            self.seen = json.loads(row[0])
        self.db.commit()

    def _save_clock(self):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES('clock',?)",
                        (json.dumps(self.clock.to_dict()),))
        self.db.execute(
            "INSERT OR REPLACE INTO meta VALUES('seen_op_ids',?)",
            (json.dumps(self.seen),))
        self.db.commit()

    def write(self, record_id: str, fields: Dict[str, Any],
              priority: int = 5, deleted: bool = False) -> Operation:
        # Client pre-check (0.9.0): refuse by name before ticking the
        # clock or queueing, so an out-of-envelope write consumes no
        # seq and never reaches the hub.
        check_id("record_id", record_id)
        validate_fields(fields, "fields")
        check_int("priority", priority, 1, 10)
        if not isinstance(deleted, bool):
            raise ResourceLimitError("deleted must be a boolean")
        seq = self.clock.tick(self.site_id)
        op = Operation.new(record_id, self.site_id, seq, fields,
                           deps=self.clock.to_dict(), priority=priority,
                           deleted=deleted)
        self.db.execute("INSERT OR IGNORE INTO queue VALUES(?,?,0)",
                        (op.op_id, json.dumps(op.to_dict(), ensure_ascii=False)))
        self.db.commit()
        self._save_clock()
        return op

    def pending(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM queue WHERE acked=0").fetchone()[0]

    def _call(self, method: str, path: str, body: Optional[dict] = None):
        data = json.dumps(body).encode() if body is not None else None
        if data is not None and len(data) > MAX_BODY_BYTES:
            raise ResourceLimitError(
                f"request body of {len(data)} bytes exceeds the "
                f"{MAX_BODY_BYTES}-byte limit")
        req = urllib.request.Request(
            self.hub_url + path, method=method, data=data,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ResourceLimitError(
                f"hub response exceeds the {MAX_RESPONSE_BYTES}-byte "
                f"limit")
        return json.loads(raw)

    def sync(self, budget_bytes: int) -> Dict[str, Any]:
        check_int("budget_bytes", budget_bytes, 0, MAX_BUDGET_BYTES)
        if len(self.seen) > MAX_SEEN_OP_IDS:
            raise ResourceLimitError(
                f"seen_op_ids holds {len(self.seen)} exceptions, over "
                f"the {MAX_SEEN_OP_IDS} limit; sync with a larger "
                f"budget so coverage can advance")
        rows = self.db.execute(
            "SELECT payload FROM queue WHERE acked=0").fetchall()
        ops = [json.loads(r[0]) for r in rows]
        # Push: the hub accepts idempotently; we send our whole queue only
        # if it fits, otherwise the highest-priority prefix that fits.
        # The site runs JARYAN locally too: same algorithm, both directions.
        now = time.time()
        items = [PendingOp(op_id=o["op_id"], site_id=self.site_id,
                           cost=len(json.dumps(o, ensure_ascii=False).encode()),
                           priority=o["priority"],
                           age_seconds=max(0.0, now - o["created_at"]))
                 for o in ops]
        sched = jaryan_schedule(items, budget_bytes, use_fairness=False)
        chosen = set(sched.selected)
        push = [o for o in ops if o["op_id"] in chosen]
        spent = sched.total_cost
        # Push in bounded chunks (0.9.0): each request stays within
        # the hub's body and batch caps however large the queue or
        # the individual ops are; a chunk is acked only after the
        # hub accepts it.
        pushed = {"accepted": 0, "duplicates": 0}
        chunk, chunk_bytes = [], 0
        def flush(chunk):
            if not chunk:
                return
            result = self._call("POST", "/ops", {"operations": chunk})
            pushed["accepted"] += result.get("accepted", 0)
            pushed["duplicates"] += result.get("duplicates", 0)
            for o in chunk:
                self.db.execute(
                    "UPDATE queue SET acked=1 WHERE op_id=?", (o["op_id"],))
            self.db.commit()
        for o in push:
            size = len(json.dumps(o, ensure_ascii=False).encode()) + 1
            if chunk and (len(chunk) >= MAX_OPS_PER_BATCH
                          or chunk_bytes + size > MAX_BODY_BYTES - 64):
                flush(chunk)
                chunk, chunk_bytes = [], 0
            chunk.append(o)
            chunk_bytes += size
        flush(chunk)
        # Pull: hub runs JARYAN against the same budget for the return leg.
        plan = self._call("POST", "/sync/plan",
                          {"clock": self.clock.to_dict(),
                           "budget_bytes": budget_bytes,
                           "seen_op_ids": sorted(self.seen)})
        if "covered_clock" in plan:
            # Merge only contiguous coverage (0.3.0). Merging every
            # pulled seq would claim deferred ops below them as seen
            # and lose them permanently; pulled ops above coverage are
            # kept as seen exceptions instead.
            self.clock.merge(VectorClock(plan["covered_clock"]))
            for raw in plan["operations"]:
                self.seen[raw["op_id"]] = [raw["site_id"], raw["seq"]]
            self.seen = {oid: ss for oid, ss in self.seen.items()
                         if ss[1] > self.clock.entries.get(ss[0], 0)}
        else:  # pre-0.3.0 hub: legacy merge, documented lossy
            for raw in plan["operations"]:
                op = Operation.from_dict(raw)
                self.clock.merge(VectorClock({op.site_id: op.seq}))
        self._save_clock()
        return {"pushed": pushed, "push_bytes": spent,
                "pulled_ops": len(plan["operations"]),
                "pull_bytes": plan["sent_bytes"],
                "deferred_by_hub": plan["deferred_count"],
                "covered_clock": plan.get("covered_clock"),
                "still_pending": self.pending()}
