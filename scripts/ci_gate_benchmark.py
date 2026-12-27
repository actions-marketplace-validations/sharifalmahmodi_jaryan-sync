"""Reproduce docs/ci-gate.json: legacy 0.5.0 behaviour (measured live
before the fix, recorded below) vs the 0.6.0 gate on the shipped fixtures."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "examples" / "ci-gate"

# Measured live on unmodified 0.5.0 (2026-12-27): `jaryan gate ...` ->
# "invalid choice: 'gate'", exit 2; no action.yml; `jaryan demo` exited 0
# regardless of scheduler configuration.
LEGACY = {"gate_subcommand": "invalid choice, exit 2", "action_yml": False,
          "demo_exit": 0}


def run(candidate):
    proc = subprocess.run(
        [sys.executable, "-m", "jaryan", "gate", "--baseline",
         str(FIX / "baseline.json"), "--candidate", str(FIX / candidate),
         "--format", "json"], capture_output=True, text=True)
    return proc.returncode, json.loads(proc.stdout)


def main():
    pass_code, passing = run("candidate-pass.json")
    fail_code, regressed = run("candidate-regressed.json")
    missing = subprocess.run(
        [sys.executable, "-m", "jaryan", "gate", "--baseline",
         str(FIX / "baseline.json"), "--candidate", "/nonexistent.json"],
        capture_output=True, text=True)
    out = {"legacy_0_5_0_measured_live": LEGACY,
           "passing_exit": pass_code, "passing": passing,
           "regressed_exit": fail_code, "regressed": regressed,
           "missing_candidate_exit": missing.returncode,
           "residual": "policy gate over scheduled (modelled) value, not "
                       "realised field delivery; thresholds are operator "
                       "choice"}
    (ROOT / "docs" / "ci-gate.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
