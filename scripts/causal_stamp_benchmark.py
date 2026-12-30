"""Causal-stamp benchmark (0.7.0): a causally-later edit must win LWW.

Pre-registered bars (declared before the fix, 2026-12-29):
  B1  busy->quiet causal edit: clinic-a writes record r at seq s
      (s = 1..200, client-style deps = full vector clock incl. own
      seq, exactly as JaryanClient.write builds them); clinic-b has
      seen that write (deps include clinic-a: s) and edits r at its
      own seq 1. The causally-later value must win in 200/200 cases.
  B2  cross-site delete->recreate: clinic-a deletes r at seq 100;
      clinic-b, having seen the delete, recreates r at seq 1.
      Result must be deleted=False with the new value.
  B3  convention invariance: the same causal history expressed with
      deps including the writer's own seq (client style) and with
      deps excluding it (deps[own] = seq-1, test-suite style) must
      give identical stamp depths and the same winner.
  B4  controls unchanged: same-site delete->recreate resurrects;
      latest delete still deletes; concurrent writes converge to the
      same digest in both delivery orders (with duplicates).
  B5  three-site causal chain a(seq 100) -> b(seq 1) -> c(seq 1),
      each having seen the previous write: final value is c's.

Measured live on unmodified 0.6.0 before the fix (recorded in
LEGACY_0_6_0 below): B1 won 2/200, B2 stayed deleted (clinic-b
needed seq 50 to resurrect), B3 depths differed by convention and
the stale value won both ways, B5 final value was a's. Root cause:
RecordState._stamp computed depth = sum(deps.values()) + seq, so a
busy site's own history was counted roughly twice (seq 100 with
deps {self: 100} -> depth 200) while a quiet site that had seen
all 100 writes and added one of its own scored 102. Causal depth
is the vector-clock sum with the writer's own entry counted once.

This script evaluates the *current* code against the bars and
writes docs/causal-stamp.json. Exit code 0 iff every bar holds.
"""
import itertools
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from jaryan.model import Operation, RecordState, materialise  # noqa: E402

LEGACY_0_6_0 = {
    "b1_causal_edit_wins_of_200": 2,
    "b2_recreate_deleted": True,
    "b2_clinic_b_seq_needed_to_resurrect": 50,
    "b3_stamp_depths_incl_own": [200, 102],
    "b3_stamp_depths_excl_own": [199, 101],
    "b3_winner_incl_own": "old",
    "b3_winner_excl_own": "old",
    "b5_final_value": "a",
}


def client_op(oid, rec, site, seq, fields, seen=None, deleted=False):
    """Op as JaryanClient.write builds it: deps = full clock incl. own."""
    deps = dict(seen or {})
    deps[site] = seq
    return Operation(oid, rec, site, seq, fields, deps=deps, deleted=deleted)


def main():
    # B1: busy -> quiet causal edit sweep.
    wins = 0
    for s in range(1, 201):
        a = client_op("a", "r", "clinic-a", s, {"v": "old"})
        b = client_op("b", "r", "clinic-b", 1, {"v": "new"},
                      seen={"clinic-a": s})
        wins += materialise([a, b])["r"].values()["v"] == "new"

    # B2: cross-site delete -> recreate.
    delete = client_op("a", "r", "clinic-a", 100, {}, deleted=True)
    recreate = client_op("b", "r", "clinic-b", 1, {"v": "recreated"},
                         seen={"clinic-a": 100})
    b2 = materialise([delete, recreate])["r"]

    # B3: convention invariance (incl-own vs excl-own deps).
    a_in = client_op("a", "r", "clinic-a", 100, {"v": "old"})
    b_in = client_op("b", "r", "clinic-b", 1, {"v": "new"},
                     seen={"clinic-a": 100})
    a_ex = Operation("a", "r", "clinic-a", 100, {"v": "old"},
                     deps={"clinic-a": 99})
    b_ex = Operation("b", "r", "clinic-b", 1, {"v": "new"},
                     deps={"clinic-a": 100, "clinic-b": 0})
    depths_in = [RecordState._stamp(a_in)[0], RecordState._stamp(b_in)[0]]
    depths_ex = [RecordState._stamp(a_ex)[0], RecordState._stamp(b_ex)[0]]
    winner_in = materialise([a_in, b_in])["r"].values()["v"]
    winner_ex = materialise([a_ex, b_ex])["r"].values()["v"]

    # B4: controls.
    same_site = materialise([
        client_op("d", "r", "clinic-a", 2, {}, deleted=True),
        client_op("w", "r", "clinic-a", 3, {"v": 1}),
    ])["r"]
    latest_delete = materialise([
        client_op("w", "r", "clinic-a", 1, {"v": 1}),
        client_op("d", "r", "clinic-a", 2, {}, deleted=True),
    ])["r"]
    conc = [client_op("a", "r", "clinic-a", 5, {"v": "a"}),
            client_op("b", "r", "clinic-b", 3, {"v": "b"})]
    digests = {materialise(list(p) + conc)["r"].digest()
               for p in itertools.permutations(conc)}

    # B5: three-site causal chain.
    chain = [client_op("a", "r", "clinic-a", 100, {"v": "a"}),
             client_op("b", "r", "clinic-b", 1, {"v": "b"},
                       seen={"clinic-a": 100}),
             client_op("c", "r", "clinic-c", 1, {"v": "c"},
                       seen={"clinic-a": 100, "clinic-b": 1})]
    b5 = materialise(chain)["r"].values()["v"]

    bars = {
        "B1_causal_edit_wins_200_of_200": wins == 200,
        "B2_recreate_resurrects": (not b2.deleted
                                   and b2.values() == {"v": "recreated"}),
        "B3_convention_invariant": (depths_in == depths_ex
                                    and winner_in == winner_ex == "new"),
        "B4_controls_unchanged": (not same_site.deleted
                                  and latest_delete.deleted
                                  and len(digests) == 1),
        "B5_chain_final_is_c": b5 == "c",
    }
    out = {
        "legacy_0_6_0_measured_live": LEGACY_0_6_0,
        "current": {
            "b1_causal_edit_wins_of_200": wins,
            "b2_recreate_deleted": b2.deleted,
            "b2_recreate_values": b2.values(),
            "b3_stamp_depths_incl_own": depths_in,
            "b3_stamp_depths_excl_own": depths_ex,
            "b3_winner_incl_own": winner_in,
            "b3_winner_excl_own": winner_ex,
            "b5_final_value": b5,
        },
        "bars": bars,
        "all_bars_hold": all(bars.values()),
        "residual": "stamp depth still trusts the claimed deps vector "
                    "of an authenticated site (envelope bounds on deps/"
                    "priority are a separate contract); concurrent "
                    "writes still resolve by causal depth then site "
                    "tie-break, so a busy site wins concurrent edits "
                    "by design",
    }
    (ROOT / "docs" / "causal-stamp.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print("Jaryan causal-stamp benchmark (pre-registered bars B1-B5)")
    print(f"  legacy 0.6.0: causal edit wins "
          f"{LEGACY_0_6_0['b1_causal_edit_wins_of_200']}/200, "
          f"recreate deleted={LEGACY_0_6_0['b2_recreate_deleted']} "
          f"(resurrect at clinic-b seq "
          f"{LEGACY_0_6_0['b2_clinic_b_seq_needed_to_resurrect']}), "
          f"chain final={LEGACY_0_6_0['b5_final_value']!r}")
    print(f"  current:      causal edit wins {wins}/200, "
          f"recreate deleted={b2.deleted} values={b2.values()}, "
          f"depths incl={depths_in} excl={depths_ex}, "
          f"winner={winner_in!r}/{winner_ex!r}, chain final={b5!r}")
    for name, ok in bars.items():
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print(f"  all bars hold: {all(bars.values())}")
    return 0 if all(bars.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
