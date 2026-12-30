"""CI sync-schedule gate (0.6.0): fail a pipeline when a scheduler-config
change starves small sites or drops high-priority operations.

Before 0.6.0 Jaryan had no gate subcommand and no GitHub Action, so
removing the fairness floor, switching off the staleness/re-edit terms
or cutting the session budget passed any pipeline silently — demo and
loadtest exit 0 regardless. `jaryan gate` schedules a baseline and a
candidate scenario (pending-op workload + scheduler config) with the
same JARYAN scheduler and compares delivered value, worst-site value
coverage (the equity axis: a rural clinic must not be the site silently
starved), high-priority (>=8) value coverage and budget use. Delivered
value is always scored with the full value model (priority x staleness
x re-edit), even when a candidate config disables those terms, so
switching a term off shows up as the loss it is.

This is a policy gate over scheduled (modelled) value, not realised
field delivery: thresholds are the operator's choice, and passing does
not prove field performance. Scenarios are parsed strictly; anything
uninterpretable is refused by name.
"""
from __future__ import annotations

import math

from .limits import (MAX_BUDGET_BYTES, MAX_COST_BYTES, MAX_DEPS_PER_OP,
                     MAX_GATE_OPS, MAX_ID_CHARS, check_number)
from .scheduler import PendingOp, jaryan_schedule, op_value


class GateRefusal(ValueError):
    """Scenario refused by name (CLI exit 3)."""


_OP_KEYS = {"op_id", "site_id", "cost", "priority", "age_seconds",
            "reedit_prob", "deps", "record_id"}
_CONFIG_KEYS = {"floor_share", "tau", "use_staleness", "use_reedit",
                "use_fairness", "use_closure", "use_compaction"}


def _num(value, name, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not lo <= value <= hi:
        raise GateRefusal(f"{name} must be a number in [{lo}, {hi}], "
                          f"got {value!r}")
    return float(value)


def parse_scenario(body, label="scenario"):
    if not isinstance(body, dict):
        raise GateRefusal(f"{label} must be a JSON object")
    unknown = set(body) - {"budget_bytes", "config", "ops"}
    if unknown:
        raise GateRefusal(f"{label}: unknown keys {sorted(unknown)}")
    budget = body.get("budget_bytes")
    if isinstance(budget, bool) or not isinstance(budget, int) \
            or not 1 <= budget <= MAX_BUDGET_BYTES:
        raise GateRefusal(f"{label}.budget_bytes must be a positive int, "
                          f"got {budget!r}")
    config = body.get("config") or {}
    if not isinstance(config, dict):
        raise GateRefusal(f"{label}.config must be an object")
    unknown = set(config) - _CONFIG_KEYS
    if unknown:
        raise GateRefusal(f"{label}.config: unknown keys {sorted(unknown)}")
    kwargs = {}
    if "floor_share" in config:
        kwargs["floor_share"] = _num(config["floor_share"],
                                     f"{label}.config.floor_share", 0, 1)
    if "tau" in config:
        kwargs["tau"] = _num(config["tau"], f"{label}.config.tau", 1, 1e12)
    for key in ("use_staleness", "use_reedit", "use_fairness",
                "use_closure", "use_compaction"):
        if key in config:
            if not isinstance(config[key], bool):
                raise GateRefusal(f"{label}.config.{key} must be a boolean, "
                                  f"got {config[key]!r}")
            kwargs[key] = config[key]
    raw_ops = body.get("ops")
    if not isinstance(raw_ops, list) or not raw_ops \
            or len(raw_ops) > MAX_GATE_OPS:
        raise GateRefusal(
            f"{label}.ops must be a non-empty list of at most "
            f"{MAX_GATE_OPS} ops")
    ops, seen = [], set()
    for i, raw in enumerate(raw_ops):
        where = f"{label}.ops[{i}]"
        if not isinstance(raw, dict):
            raise GateRefusal(f"{where} must be an object")
        unknown = set(raw) - _OP_KEYS
        if unknown:
            raise GateRefusal(f"{where}: unknown keys {sorted(unknown)}")
        op_id, site_id = raw.get("op_id"), raw.get("site_id")
        if not isinstance(op_id, str) or not op_id \
                or len(op_id) > MAX_ID_CHARS:
            raise GateRefusal(f"{where}.op_id must be a non-empty string")
        if op_id in seen:
            raise GateRefusal(f"{where}.op_id {op_id!r} is duplicated")
        seen.add(op_id)
        if not isinstance(site_id, str) or not site_id \
                or len(site_id) > MAX_ID_CHARS:
            raise GateRefusal(f"{where}.site_id must be a non-empty string")
        cost = raw.get("cost")
        if isinstance(cost, bool) or not isinstance(cost, int) \
                or not 1 <= cost <= MAX_COST_BYTES:
            raise GateRefusal(f"{where}.cost must be a positive int, "
                              f"got {cost!r}")
        deps = raw.get("deps") or []
        if not isinstance(deps, list) or len(deps) > MAX_DEPS_PER_OP \
                or not all(isinstance(d, str)
                           and 0 < len(d) <= MAX_ID_CHARS for d in deps):
            raise GateRefusal(f"{where}.deps must be a list of op_id strings")
        record_id = raw.get("record_id")
        if record_id is not None and (not isinstance(record_id, str)
                                      or len(record_id) > MAX_ID_CHARS):
            raise GateRefusal(f"{where}.record_id must be a string or null")
        ops.append(PendingOp(
            op_id=op_id, site_id=site_id, cost=cost,
            priority=_num(raw.get("priority", 5.0), f"{where}.priority", 1, 10),
            age_seconds=_num(raw.get("age_seconds", 0.0),
                             f"{where}.age_seconds", 0, 1e12),
            reedit_prob=_num(raw.get("reedit_prob", 0.0),
                             f"{where}.reedit_prob", 0, 1),
            deps=set(deps), record_id=record_id))
    return budget, kwargs, ops


def schedule_metrics(body, label="scenario") -> dict:
    """Schedule one scenario and return the gate's comparison metrics."""
    budget, kwargs, ops = parse_scenario(body, label)
    # Fresh copies: the scheduler mutates deps during compaction.
    fresh = [PendingOp(o.op_id, o.site_id, o.cost, o.priority,
                       o.age_seconds, o.reedit_prob, set(o.deps),
                       o.record_id) for o in ops]
    sched = jaryan_schedule(fresh, budget, **kwargs)
    selected = set(sched.selected)
    # Score with the full value model regardless of candidate toggles.
    values = {o.op_id: op_value(o) for o in ops}
    total = sum(values.values())
    delivered = sum(values[oid] for oid in selected)
    sites = sorted({o.site_id for o in ops})
    per_site = {}
    for site in sites:
        site_total = sum(values[o.op_id] for o in ops if o.site_id == site)
        site_got = sum(values[o.op_id] for o in ops
                       if o.site_id == site and o.op_id in selected)
        per_site[site] = round(100.0 * site_got / site_total, 2) \
            if site_total else 100.0
    worst_site = min(per_site, key=per_site.get)
    high = [o for o in ops if o.priority >= 8]
    high_total = sum(values[o.op_id] for o in high)
    high_got = sum(values[o.op_id] for o in high if o.op_id in selected)
    return {
        "budget_bytes": budget,
        "ops": len(ops),
        "selected_ops": len(selected),
        "bytes_used": sched.total_cost,
        "budget_use_pct": round(100.0 * sched.total_cost / budget, 2),
        "delivered_value": round(delivered, 3),
        "value_coverage_pct": round(100.0 * delivered / total, 2)
        if total else 100.0,
        "per_site_value_coverage_pct": per_site,
        "worst_site": worst_site,
        "worst_site_coverage_pct": per_site[worst_site],
        "high_priority_coverage_pct": round(100.0 * high_got / high_total, 2)
        if high_total else None,
    }


def compare_scenarios(baseline_body, candidate_body, *,
                      max_value_drop_pct: float = 2.0,
                      max_worst_site_drop_pp: float = 2.0,
                      max_high_priority_drop_pp: float = 2.0) -> dict:
    """Compare candidate against baseline; return metrics + violations."""
    for name, value in (("max_value_drop_pct", max_value_drop_pct),
                        ("max_worst_site_drop_pp", max_worst_site_drop_pp),
                        ("max_high_priority_drop_pp",
                         max_high_priority_drop_pp)):
        try:
            check_number(name, value, 0, 100)
        except ValueError as e:
            raise GateRefusal(str(e)) from None
    base = schedule_metrics(baseline_body, "baseline")
    cand = schedule_metrics(candidate_body, "candidate")
    violations = []
    if base["delivered_value"] > 0:
        pct = round(100.0 * (base["delivered_value"]
                             - cand["delivered_value"])
                    / base["delivered_value"], 2)
        if pct > max_value_drop_pct:
            violations.append(
                f"delivered value dropped {pct}% "
                f"({base['delivered_value']} -> {cand['delivered_value']}), "
                f"allowed {max_value_drop_pct}%")
    drop = round(base["worst_site_coverage_pct"]
                 - cand["worst_site_coverage_pct"], 2)
    if drop > max_worst_site_drop_pp:
        violations.append(
            f"worst-site value coverage dropped {drop}pp "
            f"({base['worst_site']} {base['worst_site_coverage_pct']}% -> "
            f"{cand['worst_site']} {cand['worst_site_coverage_pct']}%), "
            f"allowed {max_worst_site_drop_pp}pp")
    if base["high_priority_coverage_pct"] is not None and \
            cand["high_priority_coverage_pct"] is not None:
        hp_drop = round(base["high_priority_coverage_pct"]
                        - cand["high_priority_coverage_pct"], 2)
        if hp_drop > max_high_priority_drop_pp:
            violations.append(
                f"high-priority value coverage dropped {hp_drop}pp "
                f"({base['high_priority_coverage_pct']}% -> "
                f"{cand['high_priority_coverage_pct']}%), "
                f"allowed {max_high_priority_drop_pp}pp")
    return {"baseline": base, "candidate": cand,
            "violations": violations, "passed": not violations}
