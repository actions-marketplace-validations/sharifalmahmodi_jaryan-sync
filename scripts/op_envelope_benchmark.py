"""Op-envelope benchmark (0.8.0): the wire op envelope is bounded.

Pre-registered bars (declared before the fix, 2026-12-30):
  B1  stamp-poison envelope refused by name: deps claiming another
      site at seq 10**12, own seq 10**12, and negative deps entries
      are each refused with MalformedOperation naming the field.
      (Before: all accepted; the deps-poison op's causal depth beat a
      legitimate seq-5000 edit that had seen it, freezing the record.)
  B2  priority envelope: priority outside the documented 1..10
      (0, 11, 10**9, -5) refused by name; 1 and 10 accepted.
      (Before: any int accepted, so one op could claim priority
      10**9 and dominate the scheduler's value model.)
  B3  non-finite numbers refused by name: created_at NaN/+inf/-inf
      and NaN/+inf nested anywhere inside fields. (Before: accepted
      and stored; the canonical payload then contained bare NaN /
      Infinity tokens that strict JSON parsers reject, so one op
      could make the stored log unparseable to non-Python clients.)
  B4  unknown op keys refused by name: a typo'd "priorty": 10 must
      not silently become the default priority 5. (Before: unknown
      keys were dropped by Operation.from_dict without a word.)
  B5  controls unchanged: a client-style op is accepted byte-identical
      (to_dict round-trips), boundary values accepted (priority 1/10,
      deps entry 0, seq 1, created_at 0), HTTP POST /ops valid push
      200 accepted=1, exact re-push still counts as duplicate, and a
      poison push over HTTP is 400 MalformedOperation with zero
      writes (ops count and record unchanged).

This script evaluates the *current* code against the bars and writes
docs/op-envelope.json. Exit code 0 iff every bar holds.
"""
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from jaryan.model import Operation, canonical_json, materialise  # noqa: E402
from jaryan.server import MalformedOperation, parse_operation, serve  # noqa: E402
from jaryan.store import Store  # noqa: E402

LEGACY_0_7_0 = {
    "b1_all_accepted": True,
    "b1_poison_winner_if_in_log": "poison",
    "b2_priority_0_11_1e9_neg5_all_accepted": True,
    "b3_non_finite_all_accepted": True,
    "b3_nan_payload_strict_json_parse": "rejected",
    "b4_priorty_typo_accepted_effective_priority": 5,
    "b5_http_poison_status": 200,
    "b5_ops_before_after_poison": [1, 2],
    "b5_record_values_after_poison": {"v": "poison"},
    "summary": "deps/seq 10**12, negative deps, priority 0/11/10**9/-5, "
               "created_at NaN/inf and nested NaN/inf fields all "
               "accepted; typo'd priorty=10 silently became priority "
               "5; poison op pushed over HTTP 200 and overwrote the "
               "record; NaN payload rejected by strict JSON parsers",
}


def raw_op(**over):
    raw = {"op_id": "op-1", "record_id": "rec-1", "site_id": "clinic-a",
           "seq": 1, "fields": {"v": 1}, "deps": {"clinic-a": 1},
           "priority": 5, "created_at": 1700000000.0, "deleted": False}
    raw.update(over)
    return raw


def verdict(raw):
    """'accepted' or the refusal detail, for one wire op dict."""
    try:
        parse_operation(raw)
        return "accepted"
    except MalformedOperation as exc:
        return f"refused: {exc}"


def main():
    # B1: stamp-poison envelope.
    b1 = {
        "deps_other_1e12": verdict(raw_op(deps={"clinic-b": 10 ** 12})),
        "seq_1e12": verdict(raw_op(seq=10 ** 12)),
        "deps_negative": verdict(raw_op(deps={"clinic-b": -500})),
    }
    # Consequence probe (direct construction, bypassing the door, to
    # show what an accepted poison op does once in the log): depth
    # 10**12 + 1 beats a legit seq-5000 edit that saw the poison op.
    poison = Operation("p", "rec-1", "clinic-a", 1, {"v": "poison"},
                       deps={"clinic-b": 10 ** 12})
    legit = Operation("l", "rec-1", "clinic-b", 5000, {"v": "legit"},
                      deps={"clinic-a": 1, "clinic-b": 5000})
    poison_winner = materialise([poison, legit])["rec-1"].values()["v"]

    # B2: priority envelope.
    b2 = {f"priority_{p}": verdict(raw_op(priority=p))
          for p in (0, 11, 10 ** 9, -5, 1, 10)}

    # B3: non-finite numbers, incl. nested inside fields.
    b3 = {
        "created_at_nan": verdict(raw_op(created_at=float("nan"))),
        "created_at_inf": verdict(raw_op(created_at=float("inf"))),
        "created_at_neg_inf": verdict(raw_op(created_at=float("-inf"))),
        "fields_nested_nan": verdict(
            raw_op(fields={"dose": {"mg": [1, float("nan")]}})),
        "fields_nested_inf": verdict(
            raw_op(fields={"reading": float("inf")})),
    }
    # What an accepted NaN op does to the stored payload: canonical
    # JSON with a bare NaN token, rejected by strict JSON parsers.
    nan_payload = canonical_json(
        Operation("n", "rec-1", "clinic-a", 1,
                  {"dose": float("nan")}).to_dict()).decode()
    try:
        json.loads(nan_payload,
                   parse_constant=lambda c: (_ for _ in ()).throw(
                       ValueError(c)))
        strict_parse = "ok"
    except ValueError:
        strict_parse = "rejected"

    # B4: unknown keys (typo'd priority must not silently default).
    typo = raw_op()
    del typo["priority"]
    typo["priorty"] = 10
    b4 = {"priorty_typo": verdict(typo)}
    if b4["priorty_typo"] == "accepted":
        b4["priorty_typo_effective_priority"] = \
            parse_operation(typo).priority

    # B5: controls — client-style op, boundaries, HTTP door.
    client_raw = raw_op(priority=10, deps={"clinic-a": 1, "clinic-b": 0},
                        created_at=0)
    roundtrip_ok = parse_operation(client_raw).to_dict() == client_raw
    boundaries = {
        "priority_1": verdict(raw_op(priority=1)),
        "priority_10": verdict(raw_op(priority=10)),
        "deps_zero": verdict(raw_op(deps={"clinic-b": 0})),
        "seq_1": verdict(raw_op(seq=1)),
        "created_at_0": verdict(raw_op(created_at=0)),
    }
    store = Store(":memory:")
    store.add_admin_token()
    token = store.add_site("clinic-a", "Clinic A")
    httpd = serve(store, "127.0.0.1", 0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def push(ops):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/ops", method="POST",
            data=json.dumps({"operations": ops}).encode(),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    valid_status, valid_body = push([raw_op()])
    dup_status, dup_body = push([raw_op()])
    ops_before = store.metrics()["operations"]
    poison_status, poison_body = push(
        [raw_op(op_id="op-2", seq=2, deps={"clinic-b": 10 ** 12},
                fields={"v": "poison"})])
    ops_after = store.metrics()["operations"]
    record_value = store.get_record("rec-1")["values"]
    httpd.shutdown()

    bars = {
        "B1_stamp_poison_refused": all(
            v.startswith("refused") for v in b1.values()),
        "B2_priority_envelope": (
            all(b2[f"priority_{p}"].startswith("refused")
                for p in (0, 11, 10 ** 9, -5))
            and b2["priority_1"] == b2["priority_10"] == "accepted"),
        "B3_non_finite_refused": all(
            v.startswith("refused") for v in b3.values()),
        "B4_unknown_keys_refused": b4["priorty_typo"].startswith("refused"),
        "B5_controls_unchanged": (
            roundtrip_ok
            and all(v == "accepted" for v in boundaries.values())
            and valid_status == 200 and valid_body.get("accepted") == 1
            and dup_status == 200 and dup_body.get("duplicates") == 1
            and poison_status == 400
            and poison_body.get("error") == "MalformedOperation"
            and ops_after == ops_before
            and record_value == {"v": 1}),
    }
    out = {
        "legacy_0_7_0_measured_live": LEGACY_0_7_0,
        "current": {
            "b1": b1,
            "b1_poison_winner_if_in_log": poison_winner,
            "b2": b2,
            "b3": b3,
            "b3_nan_payload_strict_json_parse": strict_parse,
            "b4": b4,
            "b5_roundtrip_identical": roundtrip_ok,
            "b5_boundaries": boundaries,
            "b5_http_valid": [valid_status, valid_body],
            "b5_http_duplicate": [dup_status, dup_body],
            "b5_http_poison": [poison_status, poison_body],
            "b5_ops_before_after_poison": [ops_before, ops_after],
            "b5_record_values": record_value,
        },
        "bars": bars,
        "all_bars_hold": all(bars.values()),
        "residual": "envelope bounds are sanity limits at the HTTP "
                    "wire door, not proof of causal honesty: an "
                    "authenticated site can still claim large "
                    "in-bounds deps/seq and stamp depth still trusts "
                    "the claimed deps vector; direct in-process "
                    "Store/Operation construction remains the trusted "
                    "local path and is not envelope-checked; clients "
                    "sending extra op keys or out-of-envelope values "
                    "are now refused by name (declared breaking "
                    "change)",
    }
    (ROOT / "docs" / "op-envelope.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print("Jaryan op-envelope benchmark (pre-registered bars B1-B5)")
    if LEGACY_0_7_0:
        print(f"  legacy 0.7.0: {LEGACY_0_7_0['summary']}")
    print(f"  current: B1 {b1}")
    print(f"           B2 {b2}")
    print(f"           B3 {b3} strict-parse={strict_parse}")
    print(f"           B4 {b4}")
    print(f"           B5 roundtrip={roundtrip_ok} "
          f"http valid={valid_status}/{valid_body} "
          f"dup={dup_status}/{dup_body} "
          f"poison={poison_status}/{poison_body} "
          f"ops {ops_before}->{ops_after} record={record_value}")
    for name, ok in bars.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print(f"  all bars hold: {all(bars.values())}")
    return 0 if all(bars.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
