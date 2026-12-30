"""HTTP API + operations console (standard library only).

Endpoints
---------
GET  /health                  liveness, no auth
GET  /metrics                 JSON metrics (admin)
GET  /console                 Arabic RTL operations console (admin token
                              via ?token= for field laptops; header preferred)
POST /sites                   register a site (admin) -> {site_id, token};
                              re-registering rotates (revokes prior tokens)
POST /ops                     push operations (site token; ops must claim
                              the authenticated site_id -> 403
                              OpIdentityError, conflicts -> 409
                              OpConflictError, malformed/out-of-envelope
                              -> 400 MalformedOperation; admin exempt
                              from identity binding, not from conflicts
                              or the op envelope)
POST /sync/plan               given peer clock + byte budget, return the
                              JARYAN-selected operations that fit the budget
                              and what was deferred and why
GET  /records/{id}            materialised record
GET  /records                 recent records

The sync-plan endpoint is the product: the byte budget of *this* session is
a first-class input, and the response explains every deferral.
"""
from __future__ import annotations

import html
import json
import math
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import urlparse, parse_qs

from .limits import (MAX_BODY_BYTES, MAX_BUDGET_BYTES, MAX_CLOCK_ENTRIES,
                     MAX_DEPS_ENTRIES, MAX_ID_CHARS, MAX_OPS_PER_BATCH,
                     MAX_PLAN_BYTES, MAX_REEDIT_PROBS, MAX_SEEN_OP_IDS,
                     MAX_SEQ, MAX_SITE_KIND_CHARS, MAX_SITE_NAME_CHARS,
                     ResourceLimitError, check_id, check_int, check_number,
                     check_text, short, validate_clock, validate_fields)
from .model import Operation, RecordState
from .scheduler import PendingOp, jaryan_schedule
from .store import OpConflictError, OpIdentityError, Store


class MalformedOperation(ValueError):
    """An op payload that cannot be parsed; message names the problem.

    The hub maps it to HTTP 400 (0.4.0). Before 0.4.0 a malformed
    op raised an unnamed TypeError inside the handler and the
    connection dropped with no response body.
    """


_REQUIRED_OP_FIELDS = ("op_id", "record_id", "site_id", "seq", "fields")
_OP_FIELDS = frozenset(Operation.__dataclass_fields__)

# Op-envelope bounds (0.8.0; MAX_SEQ now shared from limits, 0.9.0).
# A site's seq is its own op counter: even 10,000 writes a day for a
# century stays far below 2**31 - 1, so the bound refuses only absurd
# claims, never a real clinic's history.


def _check_fields_envelope(value, where: str) -> None:
    """Refuse out-of-envelope ``fields`` (0.8.0; size caps 0.9.0).

    Delegates to ``limits.validate_fields``: finite JSON scalars,
    string keys, capped depth, and since 0.9.0 capped top-level
    keys, node count and serialised size (a 2MB field value was
    stored verbatim on 0.8.0). Refusals keep the MalformedOperation
    name the wire door has used since 0.4.0.
    """
    try:
        validate_fields(value, where)
    except ResourceLimitError as e:
        raise MalformedOperation(str(e)) from None


def parse_operation(raw, index: int = 0) -> Operation:
    """Validate one wire op dict, naming any malformation.

    0.4.0 named structural malformation; 0.8.0 adds the op envelope:
    known keys only (a typo'd "priorty" no longer silently defaults),
    seq/deps within [0, MAX_SEQ] (a claimed deps entry of 10**12
    previously froze a record against every legitimate later edit),
    priority within the documented 1..10, created_at finite and
    non-negative, and fields free of non-finite numbers. Bounds are
    sanity limits at the wire door, not proof of causal honesty: an
    authenticated site can still claim large in-bounds deps, and
    direct in-process construction remains the trusted local path.
    """
    where = f"operations[{index}]"
    if not isinstance(raw, dict):
        raise MalformedOperation(
            f"{where} must be an object, got {type(raw).__name__}")
    unknown = sorted(set(raw) - _OP_FIELDS)
    if unknown:
        raise MalformedOperation(
            f"{where} unknown field(s): {', '.join(unknown)}")
    missing = [f for f in _REQUIRED_OP_FIELDS if f not in raw]
    if missing:
        raise MalformedOperation(
            f"{where} missing required field(s): {', '.join(missing)}")
    for f in ("op_id", "record_id", "site_id"):
        if not isinstance(raw[f], str) or not raw[f] \
                or len(raw[f]) > MAX_ID_CHARS:
            raise MalformedOperation(
                f"{where}.{f} must be a non-empty string of at most "
                f"{MAX_ID_CHARS} characters")
    if isinstance(raw["seq"], bool) or not isinstance(raw["seq"], int) \
            or not 1 <= raw["seq"] <= MAX_SEQ:
        raise MalformedOperation(
            f"{where}.seq must be an integer in [1, {MAX_SEQ}], "
            f"got {short(raw['seq'])}")
    if not isinstance(raw["fields"], dict):
        raise MalformedOperation(f"{where}.fields must be an object")
    _check_fields_envelope(raw["fields"], f"{where}.fields")
    if "deps" in raw:
        if not isinstance(raw["deps"], dict) \
                or len(raw["deps"]) > MAX_DEPS_ENTRIES:
            raise MalformedOperation(
                f"{where}.deps must be an object of at most "
                f"{MAX_DEPS_ENTRIES} site_id -> integer seq entries")
        for site, seen_seq in raw["deps"].items():
            if not isinstance(site, str) or not site \
                    or len(site) > MAX_ID_CHARS:
                raise MalformedOperation(
                    f"{where}.deps keys must be site_id strings of at "
                    f"most {MAX_ID_CHARS} characters")
            if isinstance(seen_seq, bool) \
                    or not isinstance(seen_seq, int) \
                    or not 0 <= seen_seq <= MAX_SEQ:
                raise MalformedOperation(
                    f"{where}.deps[{short(site)}] must be an integer in "
                    f"[0, {MAX_SEQ}], got {short(seen_seq)}")
    if "priority" in raw and (isinstance(raw["priority"], bool)
                              or not isinstance(raw["priority"], int)
                              or not 1 <= raw["priority"] <= 10):
        raise MalformedOperation(
            f"{where}.priority must be an integer in [1, 10], "
            f"got {short(raw['priority'])}")
    if "created_at" in raw and (isinstance(raw["created_at"], bool)
                                or not isinstance(raw["created_at"],
                                                  (int, float))
                                or not math.isfinite(raw["created_at"])
                                or not 0 <= raw["created_at"] <= 2 ** 53):
        raise MalformedOperation(
            f"{where}.created_at must be a finite number in "
            f"[0, {2 ** 53}], got {short(raw['created_at'])}")
    if "deleted" in raw and not isinstance(raw["deleted"], bool):
        raise MalformedOperation(f"{where}.deleted must be a boolean")
    return Operation.from_dict(raw)


def plan_sync(store: Store, peer_clock: dict, budget_bytes: int,
              reedit_probs: Optional[dict] = None,
              seen_op_ids: Optional[list] = None) -> dict:
    """Budgeted pull plan with contiguous clock coverage (0.3.0).

    Selection under a byte budget is non-contiguous, so a peer must never
    merge pulled seqs straight into its vector clock: ops_since treats
    clock entry N as "seen everything <= N", and deferred ops below a
    selected seq would never be offered again (measured: 6,239 of 7,322
    ops unreachable on the arwiki replay, docs/clock-coverage.json).
    Instead the hub returns ``covered_clock`` — per site, the highest seq
    such that every op up to it is selected now, compacted into a
    selected survivor, already seen by the peer (``seen_op_ids``
    exceptions above the coverage line), or already under the peer
    clock. The peer merges only covered_clock and reports pulled ops
    above it as seen exceptions next session, so nothing is lost and
    nothing above a gap is re-sent.

    Compaction survivors carry the field-level LWW merge of every
    pending op of their record (the scheduler's stated proviso, which
    plan_sync previously did not honour), charged at merged wire cost.
    """
    # Resource envelope (0.9.0): every plan input is capped by name
    # before it reaches SQL or the scheduler. Before, a 10**30 clock
    # entry overflowed the SQLite binding, a 5,000-site clock built
    # an SQL expression tree SQLite refused, a string reedit_prob
    # raised a bare TypeError, and 200,000 seen_op_ids were accepted
    # (all unnamed, connection dropped over HTTP).
    validate_clock(peer_clock, "clock")
    check_int("budget_bytes", budget_bytes, 0, MAX_BUDGET_BYTES)
    if seen_op_ids is not None and (
            not isinstance(seen_op_ids, (list, tuple))
            or len(seen_op_ids) > MAX_SEEN_OP_IDS):
        raise ResourceLimitError(
            f"seen_op_ids must be a list of at most {MAX_SEEN_OP_IDS} "
            f"op_ids")
    for oid in seen_op_ids or []:
        check_id("seen_op_ids entry", oid)
    if reedit_probs is not None:
        if not isinstance(reedit_probs, dict) \
                or len(reedit_probs) > MAX_REEDIT_PROBS:
            raise ResourceLimitError(
                f"reedit_probs must be an object of at most "
                f"{MAX_REEDIT_PROBS} record entries")
        for record_id, prob in reedit_probs.items():
            check_id("reedit_probs key", record_id)
            check_number(f"reedit_probs[{short(record_id)}]", prob, 0, 1)
    seen = set(seen_op_ids or [])
    pending = [op for op in store.ops_since(peer_clock)
               if op.op_id not in seen]
    now = time.time()
    by_id = {op.op_id: op for op in pending}
    # Field-merged compaction survivor per record (max causal stamp).
    groups = {}
    for op in pending:
        groups.setdefault(op.record_id, []).append(op)
    merged, compacted_of = {}, {}
    for record_id, group in groups.items():
        if len(group) == 1:
            continue
        ordered = sorted(group, key=RecordState._stamp)
        survivor = ordered[-1]
        fields = {}
        for op in ordered:  # LWW: later stamp overwrites
            fields.update(op.fields)
        clone = Operation.from_dict(survivor.to_dict())
        clone.fields = fields
        # Tombstone register (0.5.0): the survivor carries the
        # max-stamp op's deleted value, not any(group) — a superseded
        # delete must not kill a later recreate in the same group.
        clone.deleted = survivor.deleted
        merged[survivor.op_id] = clone
        compacted_of[survivor.op_id] = [op.op_id for op in ordered[:-1]]
    # causal deps among pending ops: previous op of same site+record chain
    last_for_record = {}
    deps = {}
    for op in sorted(pending, key=lambda o: (o.created_at, o.seq)):
        prev = last_for_record.get(op.record_id)
        deps[op.op_id] = {prev} if prev else set()
        last_for_record[op.record_id] = op.op_id
    items = [PendingOp(op_id=op.op_id, site_id=op.site_id,
                       cost=(merged[op.op_id].wire_bytes
                             if op.op_id in merged else op.wire_bytes),
                       priority=op.priority,
                       age_seconds=max(0.0, now - op.created_at),
                       reedit_prob=(reedit_probs or {}).get(op.record_id, 0.0),
                       deps=deps[op.op_id],
                       record_id=op.record_id,
                       stamp=RecordState._stamp(op)) for op in pending]
    # One plan never selects more than MAX_PLAN_BYTES, however large
    # the declared budget: the response itself is bounded, and the
    # remainder is deferred to the next session (declared, 0.9.0).
    sched = jaryan_schedule(items, min(budget_bytes, MAX_PLAN_BYTES))
    selected_ids = set(sched.selected)
    compacted_ids = [oid for sid in sched.selected
                     for oid in compacted_of.get(sid, [])]
    selected = [(merged[i] if i in merged else by_id[i]).to_dict()
                for i in sched.selected]
    compacted_set = set(compacted_ids)
    deferred = [i for i in by_id
                if i not in selected_ids and i not in compacted_set]
    # Contiguous coverage per site over the hub's whole op log.
    covered_ids = selected_ids | set(compacted_ids) | seen
    seq_index = store.seq_index()
    covered_clock = {}
    for site in set(seq_index) | set(peer_clock):
        n = int(peer_clock.get(site, 0))
        index = seq_index.get(site, {})
        while (n + 1) in index and index[n + 1] in covered_ids:
            n += 1
        covered_clock[site] = n
    return {
        "budget_bytes": budget_bytes,
        "sent_bytes": sched.total_cost,
        "value_delivered": round(sched.total_value, 3),
        "per_site_bytes": sched.per_site_cost,
        "operations": selected,
        "deferred_op_ids": deferred,
        "deferred_count": len(deferred),
        "compacted_op_ids": compacted_ids,
        "covered_clock": covered_clock,
    }


def _console_html(store: Store) -> str:
    m = store.metrics()
    sites = store.list_sites()
    sessions = store.recent_sessions(10)
    records = store.list_records(10)
    def esc(x): return html.escape(str(x))
    site_rows = "".join(
        f"<tr><td>{esc(s['site_id'])}</td><td>{esc(s['name'])}</td>"
        f"<td>{esc(s['kind'])}</td></tr>" for s in sites) or \
        "<tr><td colspan=3>لا مواقع بعد</td></tr>"
    sess_rows = "".join(
        f"<tr><td>{esc(s['site_id'])}</td><td>{s['budget_bytes']:,}</td>"
        f"<td>{s['sent_bytes']:,}</td><td>{s['ops_sent']}</td>"
        f"<td>{s['ops_deferred']}</td><td>{s['value_delivered']:.1f}</td></tr>"
        for s in sessions) or "<tr><td colspan=6>لا جلسات مزامنة بعد</td></tr>"
    rec_rows = "".join(
        f"<tr><td>{esc(r['record_id'])}</td><td>{esc(json.dumps(r['values'], ensure_ascii=False)[:90])}</td></tr>"
        for r in records) or "<tr><td colspan=2>لا سجلات بعد</td></tr>"
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>جريان — لوحة التشغيل</title>
<style>
body{{font-family:system-ui,'Segoe UI',Tahoma,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:24px}}
h1{{font-size:26px;margin:0 0 4px}} .sub{{color:#94a3b8;margin-bottom:20px}}
.cards{{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:22px}}
.card{{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px 20px;min-width:150px}}
.card b{{font-size:28px;display:block;color:#38bdf8}} .card span{{color:#94a3b8;font-size:13px}}
table{{width:100%;border-collapse:collapse;background:#1e293b;border-radius:12px;overflow:hidden;margin-bottom:22px}}
th,td{{padding:10px 14px;text-align:right;border-bottom:1px solid #334155;font-size:14px}}
th{{background:#0ea5e9;color:#082f49}} h2{{font-size:18px}}
</style></head><body>
<h1>جريان Jaryan — لوحة تشغيل المزامنة</h1>
<div class="sub">مزامنة سجلات بميزانية بايت صارمة للمواقع ضعيفة الاتصال — خوارزمية JARYAN</div>
<div class="cards">
<div class="card"><b>{m['sites']}</b><span>موقع مسجل</span></div>
<div class="card"><b>{m['records']:,}</b><span>سجل</span></div>
<div class="card"><b>{m['operations']:,}</b><span>عملية</span></div>
<div class="card"><b>{m['sync_sessions']}</b><span>جلسة مزامنة</span></div>
<div class="card"><b>{m['bytes_sent_total']:,}</b><span>بايت أُرسل</span></div>
<div class="card"><b>{m['ops_deferred_total']:,}</b><span>عملية أُجّلت بذكاء</span></div>
</div>
<h2>المواقع</h2><table><tr><th>المعرف</th><th>الاسم</th><th>النوع</th></tr>{site_rows}</table>
<h2>آخر جلسات المزامنة</h2><table><tr><th>الموقع</th><th>الميزانية (بايت)</th><th>أُرسل</th><th>عمليات</th><th>مؤجلة</th><th>القيمة</th></tr>{sess_rows}</table>
<h2>أحدث السجلات</h2><table><tr><th>السجل</th><th>القيم</th></tr>{rec_rows}</table>
</body></html>"""


def make_handler(store: Store):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth(self, role=None):
            token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if not token:
                token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
            who = store.authenticate(token)
            if not who or (role and who["role"] != role and who["role"] != "admin"):
                self._send(401, {"error": "unauthorized"})
                return None
            return who

        def _body(self):
            # Resource envelope (0.9.0): refuse an oversized declared
            # body by name *before* reading it. Before, Content-Length
            # was trusted unbounded: a declared 100MB body blocked the
            # handler thread with no response, and a 5MB field value
            # was stored verbatim. Chunked encoding is refused by
            # name rather than silently unread.
            if self.headers.get("Transfer-Encoding"):
                raise ResourceLimitError(
                    "Transfer-Encoding chunked bodies are not accepted; "
                    "send Content-Length")
            raw_len = self.headers.get("Content-Length", 0)
            try:
                n = int(raw_len)
            except (TypeError, ValueError):
                raise ResourceLimitError(
                    f"Content-Length must be an integer, "
                    f"got {short(raw_len)}") from None
            if n < 0 or n > MAX_BODY_BYTES:
                raise ResourceLimitError(
                    f"Content-Length {n} exceeds the {MAX_BODY_BYTES}-"
                    f"byte request body limit")
            return json.loads(self.rfile.read(n) or b"{}")

        def _body_or_400(self):
            """Parsed JSON object body, or None after sending a named 400."""
            try:
                b = self._body()
            except ResourceLimitError as e:
                # The unread body must not be parsed as the next
                # request on a keep-alive connection.
                self.close_connection = True
                self._send(400, {"error": "ResourceLimitError",
                                 "detail": str(e)})
                return None
            except (ValueError, UnicodeDecodeError, RecursionError) as e:
                self._send(400, {"error": "MalformedRequest",
                                 "detail": "request body is not valid JSON"})
                return None
            if not isinstance(b, dict):
                self._send(400, {"error": "MalformedRequest",
                                 "detail": "request body must be a JSON object"})
                return None
            return b

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/health":
                return self._send(200, {"status": "ok", "service": "jaryan"})
            if path == "/console":
                if self._auth("admin"):
                    return self._send(200, _console_html(store), "text/html")
                return
            if path == "/metrics":
                if self._auth("admin"):
                    return self._send(200, store.metrics())
                return
            if path == "/records":
                if self._auth():
                    return self._send(200, store.list_records(100))
                return
            if path.startswith("/records/"):
                if self._auth():
                    try:
                        rec = store.get_record(path.split("/", 2)[2])
                    except ResourceLimitError as e:
                        return self._send(400, {
                            "error": "ResourceLimitError",
                            "detail": str(e)})
                    return self._send(200 if rec else 404,
                                      rec or {"error": "not found"})
                return
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/sites":
                if not self._auth("admin"):
                    return
                b = self._body_or_400()
                if b is None:
                    return
                try:
                    unknown = sorted(set(b) - {"site_id", "name", "kind"})
                    if unknown:
                        raise ResourceLimitError(
                            f"unknown field(s): {', '.join(unknown)}")
                    check_id("site_id", b.get("site_id"))
                    check_text("name", b.get("name", b["site_id"]),
                               MAX_SITE_NAME_CHARS)
                    check_text("kind", b.get("kind", "clinic"),
                               MAX_SITE_KIND_CHARS)
                except ResourceLimitError as e:
                    return self._send(400, {
                        "error": "ResourceLimitError", "detail": str(e)})
                token = store.add_site(b["site_id"],
                                       b.get("name", b["site_id"]),
                                       b.get("kind", "clinic"))
                return self._send(201, {"site_id": b["site_id"],
                                        "token": token})
            if path == "/ops":
                who = self._auth()
                if not who:
                    return
                b = self._body_or_400()
                if b is None:
                    return
                unknown = sorted(set(b) - {"operations"})
                if unknown:
                    return self._send(400, {
                        "error": "ResourceLimitError",
                        "detail": f"unknown field(s): "
                                  f"{', '.join(unknown)}"})
                raw_ops = b.get("operations", [])
                if not isinstance(raw_ops, list) \
                        or len(raw_ops) > MAX_OPS_PER_BATCH:
                    return self._send(400, {
                        "error": "ResourceLimitError",
                        "detail": f"operations must be a list of at most "
                                  f"{MAX_OPS_PER_BATCH} ops"})
                try:
                    ops = [parse_operation(o, i)
                           for i, o in enumerate(raw_ops)]
                except MalformedOperation as e:
                    return self._send(400, {"error": "MalformedOperation",
                                            "detail": str(e)})
                try:
                    # Identity contract (0.4.0): the authenticated
                    # identity is the actor; a site may only push its
                    # own ops, admin is identity-exempt, nobody is
                    # conflict-exempt. Refusals write nothing.
                    result = store.apply_ops(ops, actor=who)
                except ResourceLimitError as e:
                    return self._send(400, {"error": "ResourceLimitError",
                                            "detail": str(e)})
                except OpIdentityError as e:
                    store.audit(who["site_id"], "ops.push_refused",
                                f"OpIdentityError: {e}")
                    return self._send(403, {"error": "OpIdentityError",
                                            "detail": str(e)})
                except OpConflictError as e:
                    store.audit(who["site_id"], "ops.push_refused",
                                f"OpConflictError: {e}")
                    return self._send(409, {"error": "OpConflictError",
                                            "detail": str(e)})
                store.audit(who["site_id"], "ops.push", str(result))
                return self._send(200, result)
            if path == "/sync/plan":
                who = self._auth()
                if not who:
                    return
                b = self._body_or_400()
                if b is None:
                    return
                try:
                    # Resource envelope (0.9.0): a missing, string,
                    # negative or 10**30 budget_bytes, an oversized
                    # clock / seen list, or a non-numeric reedit_prob
                    # is refused by name with zero writes (no session
                    # logged). Before, each dropped the connection
                    # unnamed or was silently accepted.
                    unknown = sorted(set(b) - {"clock", "budget_bytes",
                                               "reedit_probs",
                                               "seen_op_ids"})
                    if unknown:
                        raise ResourceLimitError(
                            f"unknown field(s): {', '.join(unknown)}")
                    if "budget_bytes" not in b:
                        raise ResourceLimitError(
                            "budget_bytes is required")
                    plan = plan_sync(store, b.get("clock", {}),
                                     b["budget_bytes"],
                                     b.get("reedit_probs"),
                                     seen_op_ids=b.get("seen_op_ids"))
                except ResourceLimitError as e:
                    return self._send(400, {
                        "error": "ResourceLimitError", "detail": str(e)})
                store.log_session(who["site_id"], plan["budget_bytes"],
                                  plan["sent_bytes"],
                                  len(plan["operations"]),
                                  plan["deferred_count"],
                                  plan["value_delivered"])
                return self._send(200, plan)
            return self._send(404, {"error": "not found"})

    return Handler


def serve(store: Store, host: str = "0.0.0.0", port: int = 8790) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(store))
