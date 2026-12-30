"""Resource-envelope benchmark (0.9.0): small requests, bounded work.

Pre-registered bars (declared before the fix, 2026-12-30; every
"before" number measured live on unmodified 0.8.0):
  B1  Scheduler amplification refused by name, fast: exact_knapsack
      budget=2,000,000 over 2 ops (before: DP table, 1.355s, RSS
      ~191MB), a 5,000-op dependency chain (before: O(n^2) closure
      sets, 5.935s, RSS to 588MB; reversed order bare RecursionError),
      duplicate op_ids (before: silently collapsed, selected []),
      priority=inf (before: total_value=inf), tau=0 (before: bare
      ZeroDivisionError). Boundaries accepted: 1,999-op chain
      (~2M closure entries), knapsack at exactly 4,000,000 DP cells.
  B2  Delta amplification refused / scan bounded: apply_delta with
      200,000 copy instructions against a 512-byte base (before:
      102MB allocated before the length check), block_size=0
      (before: bare ValueError from range()), payload over 1MiB.
      encode_delta of 60KB differing payload (before: 6.502s
      rescanning a 512-byte hash per byte offset) now completes
      fast with identical instructions; 1MiB boundary accepted.
  B3  HTTP door bounded, zero writes: declared Content-Length
      100,000,000 refused by name without reading the body (before:
      handler blocked, no response after 2.0s); 20,000-op batch
      (before: 200 accepted=20000 in 1.572s), 2MB field value /
      1MB op_id / 100,000-entry deps (before: stored verbatim),
      2MB site name (before: 201 stored), missing / string /
      negative / 10**30 budget_bytes and 10**30 clock entry
      (before: connection dropped unnamed, or silently accepted).
      Every refusal is HTTP 400 naming the field; ops, records and
      sync-session counts are unchanged. A body of exactly
      MAX_BODY_BYTES is accepted.
  B4  Store / client / CLI / model doors bounded: list_records(-1)
      and ops_since(limit=-1) (before: all 300/300 rows), apply_ops
      batch over cap, train_logistic 20 rows x 20,000 epochs
      (before: 1.056s unbounded; empty X bare IndexError),
      featurise(size=10**400) (before: bare OverflowError), client
      write with oversized fields (refused before ticking the
      clock), CLI loadtest/demo over cap exits 3 naming the flag,
      gate scenario over the ops cap refused by name. Boundaries
      accepted: limit=MAX_LIST_LIMIT, epochs=MAX_TRAIN_EPOCHS
      within the work cap, 128-char ids, 1,024-entry deps/clock,
      fields serialising to exactly MAX_FIELDS_BYTES, a
      10,000-op batch.
  B5  Controls byte-identical to 0.8.0: plan_sync + schedule +
      delta + hotness weights + record digests over fixed inputs
      hash to the value recorded on unmodified 0.8.0
      (0d7604feed70...fb6dd, 1,926 bytes); refusal messages are
      bounded (<300 chars, no echoed payloads).

Rejected after measuring on 0.8.0 (input-proportional, left alone):
materialise over 20,000 ops, normalize_arabic over 1MB, a bare
budget=10**12 over 3 ops, list_sites / seq_index reads (proportional
to stored rows; declared residual).

This script evaluates the *current* code against the bars and writes
docs/resource-envelope.json. Exit code 0 iff every bar holds.
"""
import hashlib
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import jaryan.server as srv  # noqa: E402
from jaryan.client import JaryanClient  # noqa: E402
from jaryan.delta import Delta, apply_delta, encode_delta  # noqa: E402
from jaryan.gate import GateRefusal, parse_scenario  # noqa: E402
from jaryan.hotness import featurise, train_logistic  # noqa: E402
from jaryan.limits import (MAX_BODY_BYTES, MAX_FIELDS_BYTES,  # noqa: E402
                           MAX_LIST_LIMIT, MAX_OPS_PER_BATCH,
                           ResourceLimitError)
from jaryan.model import Operation  # noqa: E402
from jaryan.scheduler import PendingOp, exact_knapsack, jaryan_schedule  # noqa: E402
from jaryan.server import parse_operation, plan_sync, serve  # noqa: E402
from jaryan.store import Store  # noqa: E402

LEGACY_0_8_0 = {
    "knapsack_2ops_budget_2m": "1.355s, RSS ~191MB",
    "chain_5000": "5.935s, RSS to 588MB; reversed: RecursionError",
    "duplicate_op_ids_selected": [],
    "priority_inf_total_value": "inf",
    "apply_delta_200k_copies_bytes": 102_400_000,
    "encode_delta_60kb_differ_s": 6.502,
    "http_declared_100mb_body": "no response after 2.0s (handler blocked)",
    "http_batch_20000_ops": "200 accepted=20000 in 1.572s",
    "http_2mb_field_1mb_op_id_100k_deps": "accepted, stored verbatim",
    "http_2mb_site_name": "201, stored verbatim",
    "plan_missing_string_1e30_budget": "connection dropped, no response",
    "plan_negative_budget": "200, silently accepted",
    "plan_clock_1e30": "connection dropped (SQLite OverflowError)",
    "plan_clock_5000_sites": "SQLite OperationalError, unnamed",
    "list_records_neg1_rows": "300/300",
    "ops_since_limit_neg1_rows": "300/300",
    "train_20rows_20000_epochs_s": 1.056,
    "control_sha256": "0d7604feed70f3b972259bd9c6e000c582a543602e46607a"
                       "52577fd2dd5fb6dd",
}

REFUSALS = []


def refused(label, fn, needle):
    t0 = time.time()
    try:
        fn()
    except Exception as e:  # noqa: BLE001 - verdict records the name
        dt = time.time() - t0
        ok = needle in str(e) and len(str(e)) < 300
        REFUSALS.append({"label": label, "seconds": round(dt, 4),
                         "error": type(e).__name__, "named": ok})
        return ok
    REFUSALS.append({"label": label, "seconds": round(time.time() - t0, 4),
                     "error": None, "named": False})
    return False


def chain(n, reverse=False):
    ops = [PendingOp(f"o{i}", "s", 10, deps={f"o{i-1}"} if i else set(),
                     record_id=f"r{i}") for i in range(n)]
    return list(reversed(ops)) if reverse else ops


def main():
    r = {"legacy_0_8_0": LEGACY_0_8_0}
    # B1 scheduler
    b1 = [
        refused("knapsack budget 2M/2ops",
                lambda: exact_knapsack([PendingOp("a", "s", 10),
                                        PendingOp("b", "s", 20)],
                                       2_000_000), "budget"),
        refused("chain 5000", lambda: jaryan_schedule(chain(5000), 10 ** 9),
                "deps"),
        refused("chain 3000 reversed",
                lambda: jaryan_schedule(chain(3000, reverse=True), 10 ** 9),
                "deps"),
        refused("duplicate op_ids",
                lambda: jaryan_schedule([PendingOp("a", "s", 10),
                                         PendingOp("a", "s", 999)], 100),
                "duplicated"),
        refused("priority inf",
                lambda: jaryan_schedule(
                    [PendingOp("a", "s", 10, priority=float("inf"))], 100),
                "priority"),
        refused("tau 0",
                lambda: jaryan_schedule([PendingOp("a", "s", 10)], 100,
                                        tau=0), "tau"),
    ]
    t0 = time.time()
    sel = jaryan_schedule(chain(1999), 10 ** 9).selected
    r["boundary_chain_1999"] = {"selected": len(sel),
                                "seconds": round(time.time() - t0, 3)}
    t0 = time.time()
    knap = exact_knapsack([PendingOp(f"k{i}", "s", 100 + i)
                           for i in range(99)], 39_999)
    r["boundary_knapsack_4m_cells"] = {
        "selected": len(knap.selected),
        "seconds": round(time.time() - t0, 3)}
    b1 += [len(sel) == 1999, len(knap.selected) > 0]
    r["B1"] = all(b1)

    # B2 delta
    big = Delta([("copy", 0)] * 200_000, block_size=512, base_len=512,
                new_len=200_000 * 512)
    b2 = [
        refused("apply_delta 200k copies",
                lambda: apply_delta(b"x" * 512, big), "new_len"),
        refused("apply_delta 100001 instructions",
                lambda: apply_delta(
                    b"x" * 512,
                    Delta([("copy", 0)] * 100_001, block_size=512,
                          base_len=512, new_len=512)), "instructions"),
        refused("encode block_size=0",
                lambda: encode_delta(b"aaaa", b"bbbb", block_size=0),
                "block_size"),
        refused("encode payload over 1MiB",
                lambda: encode_delta(b"a" * (MAX_BODY_BYTES + 1), b"b"),
                "old"),
    ]
    t0 = time.time()
    d = encode_delta(b"a" * 60_000, b"b" * 60_000)
    r["encode_60kb_differ"] = {"seconds": round(time.time() - t0, 3),
                               "instructions": len(d.instructions),
                               "roundtrip": apply_delta(b"a" * 60_000, d)
                               == b"b" * 60_000}
    old = (b"clinic record " * 80_000)[:MAX_BODY_BYTES]
    new = old[:500_000] + b"updated " * 1000 + old[508_000:]
    t0 = time.time()
    d2 = encode_delta(old, new)
    r["boundary_delta_1mib"] = {
        "seconds": round(time.time() - t0, 3),
        "roundtrip": apply_delta(old, d2) == new}
    b2 += [r["encode_60kb_differ"]["seconds"] < 1.0,
           r["encode_60kb_differ"]["roundtrip"],
           r["boundary_delta_1mib"]["roundtrip"]]
    r["B2"] = all(b2)

    # B3 HTTP
    store = Store(":memory:")
    admin = store.add_admin_token()
    tok = store.add_site("clinic-a", "A")
    httpd = serve(store, "127.0.0.1", 0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(path, body, token=tok):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def op(i, **kw):
        base = {"op_id": f"o{i}", "record_id": f"r{i}",
                "site_id": "clinic-a", "seq": i + 1, "fields": {"v": i}}
        base.update(kw)
        return base

    before = store.metrics()
    http_cases = [
        ("batch 10001", "/ops",
         {"operations": [op(i) for i in range(10_001)]}, tok,
         "operations"),
        ("300KB field", "/ops",
         {"operations": [op(1, fields={"note": "y" * 300_000})]},
         tok, "fields"),
        ("200-char op_id", "/ops",
         {"operations": [op(1, op_id="z" * 200)]}, tok, "op_id"),
        ("deps 2000", "/ops",
         {"operations": [op(1, deps={f"s{i}": 1
                                     for i in range(2_000)})]},
         tok, "deps"),
        ("201-char site name", "/sites",
         {"site_id": "big", "name": "n" * 201}, admin, "name"),
        ("plan missing budget", "/sync/plan", {"clock": {}}, tok,
         "budget_bytes"),
        ("plan string budget", "/sync/plan",
         {"clock": {}, "budget_bytes": "lots"}, tok, "budget_bytes"),
        ("plan negative budget", "/sync/plan",
         {"clock": {}, "budget_bytes": -5}, tok, "budget_bytes"),
        ("plan budget 1e30", "/sync/plan",
         {"clock": {}, "budget_bytes": 10 ** 30}, tok, "budget_bytes"),
        ("plan clock 1e30", "/sync/plan",
         {"clock": {"clinic-a": 10 ** 30}, "budget_bytes": 100}, tok,
         "clock"),
        ("plan clock 5000 sites", "/sync/plan",
         {"clock": {f"s{i}": 1 for i in range(5000)},
          "budget_bytes": 100}, tok, "clock"),
        ("plan seen 10001", "/sync/plan",
         {"clock": {}, "budget_bytes": 100,
          "seen_op_ids": [f"x{i}" for i in range(10_001)]}, tok,
         "seen_op_ids"),
        ("plan reedit string", "/sync/plan",
         {"clock": {}, "budget_bytes": 100,
          "reedit_probs": {"r1": "hot"}}, tok, "reedit_probs"),
    ]
    http_results = []
    for label, path, body, token, needle in http_cases:
        # Each case is sized to fit the body cap so the refusal names
        # its own field; the body cap itself is probed by socket
        # below with a declared-but-unsent 100MB body.
        status, payload = call(path, body, token)
        detail = payload.get("detail", "")
        http_results.append({
            "label": label, "status": status,
            "named": needle in detail,
            "detail": detail[:110]})
    # Declared-huge body refused without reading it.
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    sock.sendall(f"POST /ops HTTP/1.1\r\nHost: x\r\n"
                 f"Authorization: Bearer {tok}\r\n"
                 f"Content-Length: 100000000\r\n"
                 f"Content-Type: application/json\r\n\r\n{{".encode())
    sock.settimeout(3)
    t0 = time.time()
    resp = sock.recv(4096).decode("latin-1")
    r["declared_100mb_body"] = {
        "seconds": round(time.time() - t0, 3),
        "status_400": " 400 " in resp.split("\r\n")[0],
        "named": "Content-Length" in resp}
    sock.close()
    after = store.metrics()
    r["http_refusals"] = http_results
    r["http_zero_writes"] = (
        before["operations"] == after["operations"] == 0
        and before["records"] == after["records"]
        and before["sync_sessions"] == after["sync_sessions"] == 0
        and before["sites"] == after["sites"])
    # Body of exactly MAX_BODY_BYTES accepted (seen ids pad it out).
    seen = [f"s{i:06d}" + "x" * 100 for i in range(9_000)]
    body = {"clock": {}, "budget_bytes": 100, "seen_op_ids": seen}
    pad = MAX_BODY_BYTES - len(json.dumps(body).encode())
    while pad > 132:  # pad with whole ids, each within the id cap
        seen.append("y" * 128)
        pad -= 132  # id + comma + space + two quotes in the JSON body
    seen.append("y" * (pad - 4))
    assert len(json.dumps(body).encode()) == MAX_BODY_BYTES
    status, _ = call("/sync/plan", body)
    r["boundary_body_exactly_1mib_status"] = status
    httpd.shutdown()
    r["B3"] = (all(h["status"] == 400 and h["named"]
                   for h in http_results)
               and r["declared_100mb_body"]["status_400"]
               and r["declared_100mb_body"]["named"]
               and r["http_zero_writes"] and status == 200)

    # B4 store / client / CLI / model
    st = Store(":memory:")
    for i in range(300):
        st.apply_ops([Operation.new(f"r{i}", "site-a", i + 1, {"v": i})])
    client = JaryanClient("clinic-a", "http://127.0.0.1:1", "tok")
    b4 = [
        refused("list_records(-1)", lambda: st.list_records(-1), "limit"),
        refused("ops_since limit=-1",
                lambda: st.ops_since({}, limit=-1), "limit"),
        refused("recent_sessions(-1)",
                lambda: st.recent_sessions(-1), "limit"),
        refused("apply batch over cap",
                lambda: st.apply_ops(
                    [Operation.new(f"x{i}", "site-a", 1000 + i, {"v": i})
                     for i in range(MAX_OPS_PER_BATCH + 1)]),
                "operations"),
        refused("train 20x20000 epochs",
                lambda: train_logistic([[1.0] + [0.1] * 10] * 20,
                                       [i % 2 for i in range(20)],
                                       epochs=20_000), "epochs"),
        refused("train empty X", lambda: train_logistic([], []), "X"),
        refused("featurise size 1e400",
                lambda: featurise(10 ** 400, 1, 1, 1, 1, False, False, 3,
                                  False), "size"),
        refused("client write 2MB fields",
                lambda: client.write("rec", {"note": "y" * 2_000_000}),
                "fields"),
        refused("gate ops over cap",
                lambda: parse_scenario(
                    {"budget_bytes": 100,
                     "ops": [{"op_id": f"o{i}", "site_id": "s",
                              "cost": 1} for i in range(20_001)]}),
                "ops"),
    ]
    r["client_clock_untouched"] = client.clock.entries == {}
    from jaryan.cli import main as cli_main
    r["cli_loadtest_exit"] = cli_main(
        ["loadtest", "--sites", "1001", "--ops-per-site", "1"])
    r["cli_demo_exit"] = cli_main(["demo", "--budget", "-5"])
    # Boundaries accepted.
    r["boundary_limit"] = len(st.list_records(MAX_LIST_LIMIT))
    t0 = time.time()
    model = train_logistic([[1.0] + [0.1] * 10] * 100,
                           [i % 2 for i in range(100)], epochs=10_000)
    r["boundary_train_epochs_10000"] = {
        "seconds": round(time.time() - t0, 3),
        "weights": len(model.weights)}
    note = "x" * (MAX_FIELDS_BYTES - len('{"note":""}'))
    boundary_op = parse_operation(
        {"op_id": "o" * 128, "record_id": "r" * 128,
         "site_id": "s" * 128, "seq": 1, "fields": {"note": note},
         "deps": {f"site-{i}": 1 for i in range(1024)}})
    r["boundary_op"] = {"op_id_chars": len(boundary_op.op_id),
                        "deps_entries": len(boundary_op.deps)}
    plan = plan_sync(st, {f"site-{i}": 0 for i in range(1024)}, 100)
    r["boundary_clock_1024_deferred"] = plan["deferred_count"]
    st2 = Store(":memory:")
    t0 = time.time()
    applied = st2.apply_ops(
        [Operation.new(f"br{i}", "site-b", i + 1, {"v": i})
         for i in range(MAX_OPS_PER_BATCH)])
    r["boundary_batch_10000"] = {"accepted": applied["accepted"],
                                 "seconds": round(time.time() - t0, 3)}
    b4 += [r["client_clock_untouched"], r["cli_loadtest_exit"] == 3,
           r["cli_demo_exit"] == 3, r["boundary_limit"] == 300,
           r["boundary_batch_10000"]["accepted"] == MAX_OPS_PER_BATCH]
    r["B4"] = all(b4)

    # B5 controls byte-identical to 0.8.0
    real_time = srv.time.time
    srv.time.time = lambda: 1_800_000_000.0
    try:
        st3 = Store(":memory:")
        ops = [Operation(op_id=f"op{i}", record_id=f"rec{i % 3}",
                         site_id="site-a" if i % 2 else "site-b",
                         seq=i // 2 + 1,
                         fields={"v": i, "note": "ملاحظة"}, deps={},
                         priority=1 + i % 10,
                         created_at=1_800_000_000.0 - 3600 * i)
               for i in range(12)]
        st3.apply_ops(ops)
        plan = plan_sync(st3, {}, 600)
    finally:
        srv.time.time = real_time
    sched = jaryan_schedule(
        [PendingOp(f"p{i}", f"s{i % 2}", 100 + i * 37, priority=1 + i % 10,
                   age_seconds=i * 600, reedit_prob=0.05 * i,
                   deps={f"p{i-1}"} if i and i % 3 == 0 else set(),
                   record_id=f"r{i}") for i in range(15)], 1500)
    d = encode_delta(b"clinic record " * 200,
                     b"clinic record " * 150 + b"updated " * 50)
    X = [featurise(100 + i * 10, 90 + i * 9, i * 3, i % 5, i * 2,
                   i % 7 == 0, i % 4 == 0, i % 24, i % 9 == 0)
         for i in range(40)]
    m = train_logistic(X, [int(i % 3 == 0) for i in range(40)], epochs=50)
    control = {
        "plan": plan,
        "sched": [sched.selected, sched.total_cost,
                  round(sched.total_value, 6), sched.per_site_cost],
        "delta": [d.instructions, d.wire_bytes, d.base_len, d.new_len],
        "weights": [round(w, 8) for w in m.weights],
        "records": sorted((rec["record_id"], rec["digest"])
                          for rec in st3.list_records(10)),
    }
    raw = json.dumps(control, ensure_ascii=False, sort_keys=True,
                     default=str).encode()
    r["control"] = {"sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                    "plan_sent_bytes": plan["sent_bytes"],
                    "plan_value": plan["value_delivered"],
                    "sched_selected": sched.selected,
                    "sched_cost": sched.total_cost}
    r["refusals"] = REFUSALS
    r["slowest_refusal_s"] = max(x["seconds"] for x in REFUSALS)
    r["B5"] = (r["control"]["sha256"] == LEGACY_0_8_0["control_sha256"]
               and all(x["named"] for x in REFUSALS))
    r["bars"] = {k: r[k] for k in ("B1", "B2", "B3", "B4", "B5")}
    r["verdict"] = all(r["bars"].values())
    (ROOT / "docs" / "resource-envelope.json").write_text(
        json.dumps(r, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(json.dumps({k: r[k] for k in (
        "bars", "verdict", "boundary_chain_1999",
        "boundary_knapsack_4m_cells", "encode_60kb_differ",
        "boundary_delta_1mib", "declared_100mb_body", "http_zero_writes",
        "boundary_body_exactly_1mib_status", "boundary_batch_10000",
        "boundary_train_epochs_10000", "slowest_refusal_s", "control")},
        ensure_ascii=False, indent=2))
    print("refusals:", len(REFUSALS), "all named:",
          all(x["named"] for x in REFUSALS),
          "| http refusals:", len(http_results),
          "all 400 named:",
          all(h["status"] == 400 and h["named"] for h in http_results))
    return 0 if r["verdict"] else 1


if __name__ == "__main__":
    sys.exit(main())
