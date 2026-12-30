import itertools
import json
import random
import sys
import threading
import unittest
import urllib.error
import urllib.request
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from jaryan.client import JaryanClient
from jaryan.delta import (Delta, DeltaBaseMismatch, DeltaCorrupt,
                          apply_delta, encode_delta, is_cosmetic_edit)
from jaryan.limits import ResourceLimitError
from jaryan.hotness import auc, featurise, train_logistic
from jaryan.model import Operation, materialise
from jaryan.scheduler import PendingOp, exact_knapsack, jaryan_schedule
from jaryan.server import (MalformedOperation, parse_operation, plan_sync,
                           serve)
from jaryan.store import OpConflictError, OpIdentityError, Store


class TestMerge(unittest.TestCase):
    def test_convergence_any_order(self):
        rng = random.Random(3)
        ops = []
        for site in ["a", "b", "c"]:
            for seq in range(1, 21):
                ops.append(Operation.new(
                    f"rec-{seq % 5}", site, seq,
                    {rng.choice(["x", "y", "z"]): rng.randint(0, 999)},
                    deps={site: seq - 1}))
        reference = {k: v.digest() for k, v in materialise(ops).items()}
        for trial in range(30):
            shuffled = ops[:]
            rng.shuffle(shuffled)
            shuffled += rng.sample(ops, 10)  # duplicates must not matter
            got = {k: v.digest() for k, v in materialise(shuffled).items()}
            self.assertEqual(reference, got)

    def test_field_level_merge_keeps_both(self):
        a = Operation.new("r", "clinic", 1, {"name": "أحمد"})
        b = Operation.new("r", "school", 1, {"grade": 5})
        state = materialise([a, b])["r"]
        self.assertEqual(state.values(), {"name": "أحمد", "grade": 5})


class TestDelta(unittest.TestCase):
    def test_roundtrip_random(self):
        rng = random.Random(1)
        for _ in range(50):
            old = bytes(rng.randrange(256) for _ in range(rng.randint(0, 5000)))
            new = bytearray(old)
            for _ in range(rng.randint(0, 20)):
                if new:
                    new[rng.randrange(len(new))] = rng.randrange(256)
            new = bytes(new) + b"tail" * rng.randint(0, 5)
            self.assertEqual(apply_delta(old, encode_delta(old, new)), new)

    def test_identical_is_empty(self):
        d = encode_delta(b"abc" * 500, b"abc" * 500)
        self.assertEqual(d.instructions, [])

    def test_wrong_base_raises_not_corrupts(self):
        old = b"clinic record " * 200
        new = old[:1000] + b"CHANGED" + old[1007:]
        d = encode_delta(old, new)
        self.assertEqual(apply_delta(old, d), new)
        with self.assertRaises(DeltaBaseMismatch):
            apply_delta(b"stale diverged copy " * 200, d)
        with self.assertRaises(DeltaBaseMismatch):
            apply_delta(old[:-1] + b"X", d)

    def test_tampered_literal_raises(self):
        old = b"a" * 3000
        new = b"a" * 1500 + b"dose 5mg" + b"a" * 1492
        d = encode_delta(old, new)
        d.instructions = [(k, (b"dose 50mg" if k == "lit" else v))
                          for k, v in d.instructions]
        with self.assertRaises(DeltaCorrupt):
            apply_delta(old, d)

    def test_arabic_cosmetic(self):
        self.assertTrue(is_cosmetic_edit("المدرسةُ الكبيرة", "المدرسه الكبيره"))
        self.assertTrue(is_cosmetic_edit("كتـــاب", "كتاب"))
        self.assertFalse(is_cosmetic_edit("المدرسة", "المستشفى"))


class TestScheduler(unittest.TestCase):
    def _ops(self, n=200, seed=5):
        rng = random.Random(seed)
        return [PendingOp(op_id=f"op{i}", site_id=f"site{i % 4}",
                          cost=rng.randint(100, 3000),
                          priority=rng.randint(1, 10),
                          age_seconds=rng.randint(0, 86400),
                          reedit_prob=rng.random(),
                          record_id=f"rec{i % 60}") for i in range(n)]

    def test_budget_never_exceeded(self):
        for budget in [0, 100, 5000, 50000, 10**7]:
            s = jaryan_schedule(self._ops(), budget)
            self.assertLessEqual(s.total_cost, budget)

    def test_compaction_keeps_newest_only(self):
        ops = [PendingOp("old", "s", 100, 5, age_seconds=9000, record_id="r"),
               PendingOp("new", "s", 100, 5, age_seconds=10, record_id="r")]
        s = jaryan_schedule(ops, 10000)
        self.assertEqual(s.selected, ["new"])

    def test_fairness_floor_protects_small_site(self):
        ops = [PendingOp(f"big{i}", "hospital", 1000, 10, record_id=f"b{i}")
               for i in range(50)]
        ops += [PendingOp(f"small{i}", "clinic", 1000, 1, record_id=f"s{i}")
                for i in range(5)]
        s = jaryan_schedule(ops, 10000)
        self.assertGreater(s.per_site_cost.get("clinic", 0), 0)

    def test_near_exact_optimum_small(self):
        rng = random.Random(9)
        ops = [PendingOp(f"op{i}", "s", rng.randint(50, 400),
                         rng.randint(1, 10), age_seconds=0, reedit_prob=0)
               for i in range(18)]
        budget = 1500
        got = jaryan_schedule(ops, budget, use_fairness=False)
        exact = exact_knapsack(ops, budget)
        self.assertGreaterEqual(got.total_value, 0.9 * exact.total_value)

    def test_closure_deps_selected_together(self):
        ops = [PendingOp("parent", "s", 500, 1, record_id="a"),
               PendingOp("child", "s", 500, 10, deps={"parent"}, record_id="b")]
        s = jaryan_schedule(ops, 1000, use_fairness=False)
        self.assertEqual(set(s.selected), {"parent", "child"})


class TestHotness(unittest.TestCase):
    def test_learns_signal(self):
        rng = random.Random(2)
        X, y = [], []
        for _ in range(800):
            burst = rng.randint(0, 20)
            label = 1 if rng.random() < min(0.9, burst / 22) else 0
            X.append(featurise(5000, 4800, rng.randint(1, 5000), burst,
                               100, False, False, 12, False))
            y.append(label)
        model = train_logistic(X[:600], y[:600], epochs=150)
        scores = [model.predict(x) for x in X[600:]]
        self.assertGreater(auc(scores, y[600:]), 0.65)


class TestStoreAndApi(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.admin = self.store.add_admin_token()
        self.httpd = serve(self.store, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.hub = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()

    def test_auth_required(self):
        with self.assertRaises(Exception):
            urllib.request.urlopen(self.hub + "/metrics", timeout=5)

    def test_end_to_end_budgeted_sync(self):
        tok = self.store.add_site("clinic-1", "عيادة")
        client = JaryanClient("clinic-1", self.hub, tok)
        for i in range(40):
            client.write(f"rec-{i % 10}", {"v": i, "note": "نص " * 20},
                         priority=1 + i % 10)
        result = client.sync(budget_bytes=3000)
        self.assertLessEqual(result["push_bytes"], 3000)
        self.assertGreater(result["still_pending"], 0)
        result2 = client.sync(budget_bytes=10**7)
        self.assertEqual(result2["still_pending"], 0)
        self.assertEqual(self.store.metrics()["operations"], 40)

    def test_plan_respects_budget_and_compacts(self):
        tok = self.store.add_site("s1", "s1")
        ops = [Operation.new("r1", "s1", i, {"v": i, "pad": "x" * 300})
               for i in range(1, 11)]
        self.store.apply_ops(ops)
        plan = plan_sync(self.store, {}, budget_bytes=2000)
        self.assertLessEqual(plan["sent_bytes"], 2000)
        # compaction: only newest op of r1 is a candidate
        self.assertLessEqual(len(plan["operations"]), 1)

    def test_compaction_survivor_carries_merged_fields(self):
        # 0.3.0: fields set only by intermediate ops must cross inside
        # the compaction survivor, not vanish with the intermediates.
        ops = [Operation.new("r1", "s1", 1, {"name": "أحمد"}),
               Operation.new("r1", "s1", 2, {"vaccine": "BCG"}),
               Operation.new("r1", "s1", 3, {"dose": 2})]
        self.store.apply_ops(ops)
        plan = plan_sync(self.store, {}, budget_bytes=10 ** 6)
        self.assertEqual(len(plan["operations"]), 1)
        self.assertEqual(plan["operations"][0]["fields"],
                         {"name": "أحمد", "vaccine": "BCG", "dose": 2})
        self.assertEqual(sorted(plan["compacted_op_ids"]),
                         sorted([ops[0].op_id, ops[1].op_id]))
        got = materialise([Operation.from_dict(plan["operations"][0])])
        self.assertEqual(got["r1"].digest(),
                         materialise(ops)["r1"].digest())

    def test_covered_clock_never_claims_deferred_ops(self):
        # 0.3.0: a budgeted plan that selects a high seq while deferring
        # a low one must not advance coverage past the deferred op, and
        # the deferred op must be offered again next session.
        ops = []
        for i in range(1, 31):
            ops.append(Operation.new(
                f"rec-{i}", "s1", i, {"pad": "x" * 400},
                priority=10 if i == 30 else 1))
        self.store.apply_ops(ops)
        plan = plan_sync(self.store, {}, budget_bytes=3000)
        selected_seqs = {o["seq"] for o in plan["operations"]}
        covered = plan["covered_clock"]["s1"]
        deferred_seqs = {o.seq for o in ops} - selected_seqs
        self.assertTrue(deferred_seqs)
        self.assertLess(covered, min(deferred_seqs))
        # Next session with coverage + seen exceptions re-offers deferred.
        plan2 = plan_sync(self.store, plan["covered_clock"], 10 ** 6,
                          seen_op_ids=[o["op_id"]
                                       for o in plan["operations"]])
        offered = {o["seq"] for o in plan2["operations"]}
        self.assertTrue(deferred_seqs <= offered)
        self.assertEqual(plan2["covered_clock"]["s1"], 30)

    def test_budgeted_pull_eventually_complete_via_client(self):
        # End-to-end: repeated small-budget pulls lose nothing; the
        # client clock ends covering every hub op.
        tok = self.store.add_site("clinic-1", "عيادة")
        ops = [Operation.new(f"rec-{i % 12}", "hub-site", i,
                             {f"f{i % 3}": i, "pad": "y" * 120})
               for i in range(1, 121)]
        self.store.apply_ops(ops)
        client = JaryanClient("clinic-1", self.hub, tok)
        for _ in range(60):
            result = client.sync(budget_bytes=2500)
            if result["deferred_by_hub"] == 0:
                break
        self.assertEqual(result["deferred_by_hub"], 0)
        self.assertEqual(client.clock.entries.get("hub-site"), 120)
        self.assertEqual(client.seen, {})

    def test_incremental_materialise_matches_replay(self):
        ops = [Operation.new(f"r{i % 7}", "s1", i, {"v": i})
               for i in range(1, 120)]
        self.store.apply_ops(ops[:60])
        self.store.apply_ops(ops[60:])
        replay = materialise(ops)
        for rid, state in replay.items():
            self.assertEqual(self.store.get_record(rid)["digest"],
                             state.digest())


class TestIdentityContract(unittest.TestCase):
    """0.4.0: site tokens push only their own ops; conflicts refuse
    by name, atomically; re-registering a site rotates its token."""

    def setUp(self):
        self.store = Store(":memory:")
        self.admin = self.store.add_admin_token()
        self.tok_a = self.store.add_site("site-a", "A")
        self.store.add_site("site-b", "B")
        self.httpd = serve(self.store, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.hub = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()

    def _push(self, token, ops):
        body = {"operations": [o.to_dict() if hasattr(o, "to_dict") else o
                               for o in ops]}
        req = urllib.request.Request(
            self.hub + "/ops", method="POST",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    @staticmethod
    def _op(op_id, record, site, seq, fields):
        return Operation(op_id=op_id, record_id=record, site_id=site,
                         seq=seq, fields=fields, created_at=1700000000.0)

    def test_impersonation_refused_403_zero_writes(self):
        status, body = self._push(self.tok_a, [
            self._op("evil-1", "victim-rec", "site-b", 9999,
                     {"v": "attacker"})])
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "OpIdentityError")
        self.assertEqual(self.store.metrics()["operations"], 0)
        self.assertNotIn("site-b", self.store.clock())
        self.assertIsNone(self.store.get_record("victim-rec"))

    def test_identity_refusal_atomic_for_mixed_batch(self):
        with self.assertRaises(OpIdentityError):
            self.store.apply_ops([
                self._op("valid-1", "valid-rec", "site-a", 50, {"v": 1}),
                self._op("foreign-1", "foreign-rec", "site-b", 51, {"v": 1}),
            ], actor="site-a")
        self.assertEqual(self.store.metrics()["operations"], 0)

    def test_op_id_conflict_refused_409_zero_writes(self):
        self._push(self.tok_a, [
            self._op("conflict-op", "conf-rec", "site-a", 10, {"v": 1})])
        status, body = self._push(self.tok_a, [
            self._op("valid-2", "valid-rec-2", "site-a", 53, {"v": 1}),
            self._op("conflict-op", "conf-rec", "site-a", 10, {"v": 2})])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "OpConflictError")
        # Atomic: the valid companion op was not written either.
        self.assertEqual(self.store.metrics()["operations"], 1)
        self.assertIsNone(self.store.get_record("valid-rec-2"))
        self.assertEqual(self.store.get_record("conf-rec")["values"],
                         {"v": 1})

    def test_within_batch_conflicts_refused(self):
        with self.assertRaises(OpConflictError):
            self.store.apply_ops([
                self._op("wb-op", "wb-rec", "site-a", 11, {"v": 1}),
                self._op("wb-op", "wb-rec", "site-a", 11, {"v": 2}),
            ], actor="site-a")
        with self.assertRaises(OpConflictError):
            self.store.apply_ops([
                self._op("wb-seq-1", "r1", "site-a", 21, {"v": 1}),
                self._op("wb-seq-2", "r2", "site-a", 21, {"v": 2}),
            ], actor="site-a")
        self.assertEqual(self.store.metrics()["operations"], 0)

    def test_site_seq_collision_refused(self):
        self._push(self.tok_a, [
            self._op("seq-op-1", "seq-rec-1", "site-a", 20, {"v": 1})])
        status, body = self._push(self.tok_a, [
            self._op("seq-op-2", "seq-rec-2", "site-a", 20, {"v": 2})])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "OpConflictError")
        self.assertEqual(self.store.metrics()["operations"], 1)

    def test_exact_duplicate_still_counts_as_duplicate(self):
        own = self._op("own-op", "own-rec", "site-a", 30, {"v": 1})
        self.assertEqual(self._push(self.tok_a, [own]),
                         (200, {"accepted": 1, "duplicates": 0}))
        self.assertEqual(self._push(self.tok_a, [own]),
                         (200, {"accepted": 0, "duplicates": 1}))

    def test_token_rotation_revokes_old_token(self):
        token2 = self.store.add_site("site-a", "A again")
        self.assertIsNone(self.store.authenticate(self.tok_a))
        self.assertIsNotNone(self.store.authenticate(token2))
        status, _ = self._push(self.tok_a, [
            self._op("rot-op", "rot-rec", "site-a", 1, {"v": 1})])
        self.assertEqual(status, 401)
        status, body = self._push(token2, [
            self._op("rot-op", "rot-rec", "site-a", 1, {"v": 1})])
        self.assertEqual((status, body["accepted"]), (200, 1))
        rows = self.store.db.execute(
            "SELECT COUNT(*) FROM audit WHERE action='site.token_rotated'"
        ).fetchone()[0]
        self.assertEqual(rows, 1)

    def test_admin_exempt_identity_but_not_conflict(self):
        status, body = self._push(self.admin, [
            self._op("admin-op", "admin-rec", "site-b", 40, {"v": 1})])
        self.assertEqual((status, body["accepted"]), (200, 1))
        status, body = self._push(self.admin, [
            self._op("admin-op", "admin-rec", "site-b", 40, {"v": 99})])
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "OpConflictError")
        self.assertEqual(self.store.metrics()["operations"], 1)

    def test_malformed_op_named_400_no_crash(self):
        status, body = self._push(self.tok_a, [{"record_id": "r"}])
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "MalformedOperation")
        for field in ("op_id", "site_id", "seq", "fields"):
            self.assertIn(field, body["detail"])
        self.assertEqual(self.store.metrics()["operations"], 0)
        with urllib.request.urlopen(self.hub + "/health", timeout=5) as r:
            self.assertEqual(r.status, 200)


class TestTombstoneRegister(unittest.TestCase):
    """0.5.0: deletion is an LWW register, not a one-way latch."""

    def _op(self, op_id, seq, fields, deleted=False, site="clinic-a",
            deps=None):
        return Operation(op_id=op_id, record_id="rec-1", site_id=site,
                         seq=seq, fields=fields, deps=deps or {},
                         priority=5, created_at=1700000000.0 + seq,
                         deleted=deleted)

    def test_delete_then_recreate_resurrects(self):
        ops = [self._op("w1", 1, {"visits": 1}),
               self._op("d2", 2, {}, deleted=True, deps={"clinic-a": 1}),
               self._op("w3", 3, {"visits": 2}, deps={"clinic-a": 2})]
        for perm in itertools.permutations(ops):
            st = materialise(list(perm))["rec-1"]
            self.assertFalse(st.deleted)
            self.assertEqual(st.values(), {"visits": 2})

    def test_latest_delete_still_deletes_any_order(self):
        ops = [self._op("w1", 1, {"visits": 1}),
               self._op("d2", 2, {}, deleted=True, deps={"clinic-a": 1})]
        digests = set()
        for perm in itertools.permutations(ops):
            st = materialise(list(perm))["rec-1"]
            self.assertTrue(st.deleted)
            digests.add(st.digest())
        self.assertEqual(len(digests), 1)

    def test_compaction_survivor_carries_max_stamp_deleted(self):
        store = Store(":memory:")
        store.apply_ops([self._op("w1", 1, {"visits": 1}),
                         self._op("d2", 2, {}, deleted=True,
                                  deps={"clinic-a": 1}),
                         self._op("w3", 3, {"visits": 2},
                                  deps={"clinic-a": 2})])
        plan = plan_sync(store, {}, 10 ** 9)
        self.assertEqual(len(plan["operations"]), 1)
        self.assertFalse(plan["operations"][0]["deleted"])
        store2 = Store(":memory:")
        store2.apply_ops([self._op("w1", 1, {"visits": 1}),
                          self._op("d2", 2, {}, deleted=True,
                                   deps={"clinic-a": 1})])
        plan2 = plan_sync(store2, {}, 10 ** 9)
        self.assertTrue(plan2["operations"][0]["deleted"])


class TestCiGate(unittest.TestCase):
    """0.6.0: removing the fairness floor must fail by name."""

    def _scenario(self, config):
        ops = ([{"op_id": f"hosp-{i}", "site_id": "hospital-aden",
                 "cost": 150, "priority": 6, "age_seconds": 3600,
                 "reedit_prob": 0.1} for i in range(40)]
               + [{"op_id": f"clinic-{i}", "site_id": "clinic-taiz",
                   "cost": 600, "priority": 9 if i < 4 else 5,
                   "age_seconds": 7200, "reedit_prob": 0.05}
                  for i in range(12)]
               + [{"op_id": f"school-{i}", "site_id": "school-sanaa",
                   "cost": 300, "priority": 5, "age_seconds": 3600,
                   "reedit_prob": 0.2} for i in range(20)])
        return {"budget_bytes": 6000, "config": config, "ops": ops}

    def test_gate_passes_identical_and_fails_fairness_removal(self):
        from jaryan.gate import compare_scenarios
        base = self._scenario({"floor_share": 0.5})
        self.assertTrue(compare_scenarios(base, base)["passed"])
        cand = self._scenario({"floor_share": 0.0, "use_fairness": False})
        result = compare_scenarios(base, cand)
        self.assertFalse(result["passed"])
        self.assertTrue(any("worst-site" in v
                            for v in result["violations"]))
        self.assertTrue(any("high-priority" in v
                            for v in result["violations"]))
        # total value rises while equity collapses: the gate must not
        # be fooled by the aggregate.
        self.assertGreater(result["candidate"]["delivered_value"],
                           result["baseline"]["delivered_value"])

    def test_gate_refuses_uninterpretable_scenario_by_name(self):
        from jaryan.gate import GateRefusal, compare_scenarios
        base = self._scenario({"floor_share": 0.5})
        bad = self._scenario({"floor_share": 0.5, "bogus": 1})
        with self.assertRaises(GateRefusal):
            compare_scenarios(base, bad)

    def test_gate_cli_exit_codes(self):
        import json as _json
        import tempfile
        from pathlib import Path
        from jaryan.cli import main
        base = self._scenario({"floor_share": 0.5})
        cand = self._scenario({"floor_share": 0.0, "use_fairness": False})
        with tempfile.TemporaryDirectory() as td:
            b = Path(td) / "b.json"; c = Path(td) / "c.json"
            b.write_text(_json.dumps(base)); c.write_text(_json.dumps(base))
            self.assertEqual(main(["gate", "--baseline", str(b),
                                   "--candidate", str(c)]), 0)
            c.write_text(_json.dumps(cand))
            self.assertEqual(main(["gate", "--baseline", str(b),
                                   "--candidate", str(c)]), 1)
            self.assertEqual(main(["gate", "--baseline", str(b),
                                   "--candidate",
                                   str(Path(td) / "missing.json")]), 3)


class TestCausalStamp(unittest.TestCase):
    """0.7.0: causal depth counts the writer's own history once."""

    def _client_op(self, op_id, site, seq, fields, seen=None,
                   deleted=False):
        # JaryanClient.write style: deps = full clock incl. own seq.
        deps = dict(seen or {})
        deps[site] = seq
        return Operation(op_id=op_id, record_id="rec-1", site_id=site,
                         seq=seq, fields=fields, deps=deps, priority=5,
                         created_at=1700000000.0 + seq, deleted=deleted)

    def test_busy_to_quiet_causal_edit_wins(self):
        for s in (1, 2, 3, 50, 100, 200):
            a = self._client_op("a", "clinic-a", s, {"v": "old"})
            b = self._client_op("b", "clinic-b", 1, {"v": "new"},
                                seen={"clinic-a": s})
            for perm in itertools.permutations([a, b]):
                self.assertEqual(
                    materialise(list(perm))["rec-1"].values(),
                    {"v": "new"})

    def test_cross_site_delete_recreate_and_chain(self):
        delete = self._client_op("a", "clinic-a", 100, {}, deleted=True)
        recreate = self._client_op("b", "clinic-b", 1,
                                   {"v": "recreated"},
                                   seen={"clinic-a": 100})
        st = materialise([delete, recreate])["rec-1"]
        self.assertFalse(st.deleted)
        self.assertEqual(st.values(), {"v": "recreated"})
        chain = [self._client_op("a2", "clinic-a", 100, {"v": "a"}),
                 self._client_op("b2", "clinic-b", 1, {"v": "b"},
                                 seen={"clinic-a": 100}),
                 self._client_op("c2", "clinic-c", 1, {"v": "c"},
                                 seen={"clinic-a": 100, "clinic-b": 1})]
        self.assertEqual(materialise(chain)["rec-1"].values(),
                         {"v": "c"})

    def test_deps_convention_invariant_and_concurrent_control(self):
        from jaryan.model import RecordState
        a_in = self._client_op("a", "clinic-a", 100, {"v": "old"})
        b_in = self._client_op("b", "clinic-b", 1, {"v": "new"},
                               seen={"clinic-a": 100})
        a_ex = Operation("a", "rec-1", "clinic-a", 100, {"v": "old"},
                         deps={"clinic-a": 99})
        b_ex = Operation("b", "rec-1", "clinic-b", 1, {"v": "new"},
                         deps={"clinic-a": 100, "clinic-b": 0})
        self.assertEqual(RecordState._stamp(a_in),
                         RecordState._stamp(a_ex))
        self.assertEqual(RecordState._stamp(b_in),
                         RecordState._stamp(b_ex))
        self.assertEqual(materialise([a_ex, b_ex])["rec-1"].values(),
                         {"v": "new"})
        # Control: concurrent writes still converge identically in
        # both orders, duplicates included.
        conc = [self._client_op("a3", "clinic-a", 5, {"v": "a"}),
                self._client_op("b3", "clinic-b", 3, {"v": "b"})]
        digests = {materialise(list(p) + conc)["rec-1"].digest()
                   for p in itertools.permutations(conc)}
        self.assertEqual(len(digests), 1)


class TestOpEnvelope(unittest.TestCase):
    """0.8.0: the wire op envelope is bounded; refusals name the field."""

    @staticmethod
    def _raw(**over):
        raw = {"op_id": "op-1", "record_id": "rec-1",
               "site_id": "clinic-a", "seq": 1, "fields": {"v": 1},
               "deps": {"clinic-a": 1}, "priority": 5,
               "created_at": 1700000000.0, "deleted": False}
        raw.update(over)
        return raw

    def test_stamp_poison_and_priority_envelope_refused_by_name(self):
        for over, field in [
                ({"deps": {"clinic-b": 10 ** 12}}, "deps"),
                ({"seq": 10 ** 12}, "seq"),
                ({"deps": {"clinic-b": -500}}, "deps"),
                ({"priority": 0}, "priority"),
                ({"priority": 11}, "priority"),
                ({"priority": 10 ** 9}, "priority"),
                ({"priority": -5}, "priority")]:
            with self.assertRaises(MalformedOperation) as ctx:
                parse_operation(self._raw(**over))
            self.assertIn(field, str(ctx.exception))

    def test_non_finite_and_unknown_keys_refused_by_name(self):
        for over, field in [
                ({"created_at": float("nan")}, "created_at"),
                ({"created_at": float("inf")}, "created_at"),
                ({"fields": {"dose": {"mg": [1, float("nan")]}}},
                 "fields"),
                ({"fields": {"reading": float("-inf")}}, "fields")]:
            with self.assertRaises(MalformedOperation) as ctx:
                parse_operation(self._raw(**over))
            self.assertIn(field, str(ctx.exception))
        typo = self._raw()
        del typo["priority"]
        typo["priorty"] = 10  # must not silently default to 5
        with self.assertRaises(MalformedOperation) as ctx:
            parse_operation(typo)
        self.assertIn("priorty", str(ctx.exception))

    def test_boundary_values_accepted_identical(self):
        raw = self._raw(priority=10, deps={"clinic-a": 1, "clinic-b": 0},
                        created_at=0)
        self.assertEqual(parse_operation(raw).to_dict(), raw)
        self.assertEqual(parse_operation(self._raw(priority=1)).priority, 1)

    def test_poison_push_http_400_zero_writes_controls_unchanged(self):
        store = Store(":memory:")
        store.add_admin_token()
        token = store.add_site("clinic-a", "A")
        httpd = serve(store, "127.0.0.1", 0)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def push(ops):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/ops", method="POST",
                    data=json.dumps({"operations": ops}).encode(),
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            status, body = push([self._raw()])
            self.assertEqual((status, body["accepted"]), (200, 1))
            status, body = push([self._raw()])  # exact duplicate control
            self.assertEqual((status, body["duplicates"]), (200, 1))
            status, body = push([self._raw(
                op_id="op-2", seq=2, deps={"clinic-b": 10 ** 12},
                fields={"v": "poison"})])
            self.assertEqual(status, 400)
            self.assertEqual(body["error"], "MalformedOperation")
            self.assertEqual(store.metrics()["operations"], 1)
            self.assertEqual(store.get_record("rec-1")["values"], {"v": 1})
        finally:
            httpd.shutdown()


class TestResourceEnvelope(unittest.TestCase):
    """0.9.0: small requests cannot allocate/compute unboundedly."""

    def test_scheduler_amplification_refused_by_name(self):
        with self.assertRaisesRegex(ResourceLimitError, "budget"):
            exact_knapsack([PendingOp("a", "s", 10),
                            PendingOp("b", "s", 20)], 2_000_000)
        chain = [PendingOp(f"o{i}", "s", 10,
                           deps={f"o{i-1}"} if i else set(),
                           record_id=f"r{i}")
                 for i in reversed(range(3000))]
        with self.assertRaisesRegex(ResourceLimitError, "deps"):
            jaryan_schedule(chain, 10 ** 9)  # was RecursionError
        with self.assertRaisesRegex(ResourceLimitError, "duplicated"):
            jaryan_schedule([PendingOp("a", "s", 10),
                             PendingOp("a", "s", 999)], 100)
        with self.assertRaisesRegex(ResourceLimitError, "priority"):
            jaryan_schedule([PendingOp("a", "s", 10,
                                       priority=float("inf"))], 100)
        # Boundary: 1,999-op chain (~2M closure entries) accepted.
        ok = [PendingOp(f"o{i}", "s", 10, deps={f"o{i-1}"} if i else set(),
                        record_id=f"r{i}") for i in range(1999)]
        self.assertEqual(len(jaryan_schedule(ok, 10 ** 9).selected), 1999)

    def test_delta_amplification_refused_before_allocation(self):
        big = Delta([("copy", 0)] * 200_000, block_size=512, base_len=512,
                    new_len=200_000 * 512)
        with self.assertRaisesRegex(ResourceLimitError, "new_len"):
            apply_delta(b"x" * 512, big)
        with self.assertRaisesRegex(ResourceLimitError, "block_size"):
            encode_delta(b"aaaa", b"bbbb", block_size=0)
        # Differing payload no longer rescans a hash per byte offset;
        # instructions and round-trip are unchanged.
        d = encode_delta(b"a" * 60_000, b"b" * 60_000)
        self.assertEqual(apply_delta(b"a" * 60_000, d), b"b" * 60_000)

    def test_store_limits_and_batch_cap(self):
        store = Store(":memory:")
        store.apply_ops([Operation.new("r1", "site-a", 1, {"v": 1})])
        for fn in (lambda: store.list_records(-1),
                   lambda: store.ops_since({}, limit=-1),
                   lambda: store.recent_sessions(-1)):
            with self.assertRaisesRegex(ResourceLimitError, "limit"):
                fn()
        self.assertEqual(len(store.list_records(10_000)), 1)
        with self.assertRaisesRegex(ResourceLimitError, "operations"):
            store.apply_ops([Operation.new(f"x{i}", "site-a", 100 + i,
                                           {"v": i})
                             for i in range(10_001)])
        self.assertEqual(store.metrics()["operations"], 1)  # zero writes

    def test_op_size_caps_and_boundary(self):
        with self.assertRaisesRegex(Exception, "fields"):
            parse_operation({"op_id": "o1", "record_id": "r1",
                             "site_id": "s1", "seq": 1,
                             "fields": {"note": "y" * 300_000}})
        with self.assertRaisesRegex(Exception, "op_id"):
            parse_operation({"op_id": "z" * 200, "record_id": "r1",
                             "site_id": "s1", "seq": 1, "fields": {}})
        note = "x" * (262_144 - len('{"note":""}'))
        op = parse_operation({"op_id": "o" * 128, "record_id": "r1",
                              "site_id": "s1", "seq": 1,
                              "fields": {"note": note},
                              "deps": {f"site-{i}": 1
                                       for i in range(1024)}})
        self.assertEqual(len(op.deps), 1024)

    def test_plan_inputs_refused_by_name(self):
        store = Store(":memory:")
        for kwargs, needle in (
                ({"peer_clock": {"s": 10 ** 30}, "budget_bytes": 100},
                 "clock"),
                ({"peer_clock": {}, "budget_bytes": -5}, "budget_bytes"),
                ({"peer_clock": {}, "budget_bytes": "lots"},
                 "budget_bytes"),
                ({"peer_clock": {}, "budget_bytes": 100,
                  "reedit_probs": {"r": "hot"}}, "reedit_probs"),
                ({"peer_clock": {}, "budget_bytes": 100,
                  "seen_op_ids": [f"x{i}" for i in range(10_001)]},
                 "seen_op_ids")):
            with self.assertRaisesRegex(ResourceLimitError, needle):
                plan_sync(store, **kwargs)

    def test_http_oversized_refused_zero_writes(self):
        store = Store(":memory:")
        admin = store.add_admin_token()
        tok = store.add_site("clinic-a", "A")
        httpd = serve(store, "127.0.0.1", 0)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def call(path, body, token):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(body).encode(), method="POST",
                    headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            status, body = call("/sync/plan", {"clock": {}}, tok)
            self.assertEqual(status, 400)
            self.assertIn("budget_bytes", body["detail"])
            status, body = call(
                "/ops",
                {"operations": [{"op_id": "o1", "record_id": "r1",
                                 "site_id": "clinic-a", "seq": 1,
                                 "fields": {"note": "y" * 300_000}}]},
                tok)
            self.assertEqual(status, 400)
            self.assertIn("fields", body["detail"])
            status, body = call("/sites",
                                {"site_id": "big", "name": "n" * 201},
                                admin)
            self.assertEqual(status, 400)
            self.assertIn("name", body["detail"])
            metrics = store.metrics()
            self.assertEqual(
                (metrics["operations"], metrics["sync_sessions"],
                 metrics["sites"]), (0, 0, 1))
        finally:
            httpd.shutdown()

    def test_model_and_client_precheck(self):
        with self.assertRaisesRegex(ResourceLimitError, "epochs"):
            train_logistic([[1.0] * 11] * 20, [i % 2 for i in range(20)],
                           epochs=20_000)
        with self.assertRaisesRegex(ResourceLimitError, "X"):
            train_logistic([], [])
        with self.assertRaisesRegex(ResourceLimitError, "size"):
            featurise(10 ** 400, 1, 1, 1, 1, False, False, 3, False)
        client = JaryanClient("clinic-a", "http://127.0.0.1:1", "tok")
        with self.assertRaisesRegex(ResourceLimitError, "fields"):
            client.write("rec", {"note": "y" * 2_000_000})
        self.assertEqual(client.clock.entries, {})  # no seq consumed
        with self.assertRaisesRegex(ResourceLimitError, "budget_bytes"):
            client.sync(-5)


if __name__ == "__main__":
    unittest.main()
