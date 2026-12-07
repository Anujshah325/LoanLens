"""
eval/gate.py
------------
CI regression gate over an eval report JSON (docs/EVALUATION_PLAN.md EV-07, D-071).

    python -m eval.gate REPORT.json                 # check, exit 1 on failure
    python -m eval.gate REPORT.json --write-baseline  # (re)write eval/baseline_ci.json

Floors are hard limits. `max_drop` limits regression against a committed baseline taken on the
same dataset fingerprint; a different fingerprint fails the gate (the baseline is not comparable).
Decimal maths only.
"""

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

DEFAULT_THRESHOLDS = Path("eval/thresholds.yaml")
DEFAULT_BASELINE = Path("eval/baseline_ci.json")


def _values(report: dict[str, Any]) -> dict[str, Decimal | None]:
    out: dict[str, Decimal | None] = {}
    for row in report["summary"]["sc_results"]:
        raw = row.get("actual")
        out[row["id"]] = Decimal(raw) if raw not in (None, "N/A") else None
    return out


def check(
    report: dict[str, Any], thresholds: dict[str, Any], baseline: dict[str, Any]
) -> list[str]:
    """Return a list of human-readable failures (empty = pass)."""
    failures: list[str] = []
    values = _values(report)

    sha = report["metadata"].get("dataset_sha256")
    if report["metadata"].get("dataset_integrity") != "verified":
        failures.append("dataset integrity is not 'verified'")
    if sha != baseline.get("dataset_sha256"):
        failures.append(
            f"dataset fingerprint {sha} differs from baseline {baseline.get('dataset_sha256')}"
            " (regenerate the baseline deliberately with --write-baseline)"
        )

    for sc in thresholds.get("required", []):
        if values.get(sc) is None:
            failures.append(f"{sc} is missing (N/A) but required")

    for sc, floor in (thresholds.get("floors") or {}).items():
        v = values.get(sc)
        if v is not None and v < Decimal(str(floor)):
            failures.append(f"{sc} = {v} is below the floor {floor}")

    base_vals = baseline.get("values", {})
    for sc, drop in (thresholds.get("max_drop") or {}).items():
        v, b = values.get(sc), base_vals.get(sc)
        if v is None or b is None:
            continue
        if v < Decimal(b) - Decimal(str(drop)):
            failures.append(f"{sc} = {v} fell more than {drop} below baseline {b}")
    return failures


def make_baseline(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "dataset_name": report["metadata"].get("dataset_name"),
        "dataset_sha256": report["metadata"].get("dataset_sha256"),
        "git_commit": report["metadata"].get("git_commit"),
        "values": {k: str(v) for k, v in sorted(_values(report).items()) if v is not None},
    }


def main() -> int:
    p = argparse.ArgumentParser(description="LoanLens eval regression gate")
    p.add_argument("report", type=Path)
    p.add_argument("--thresholds", type=Path, default=DEFAULT_THRESHOLDS)
    p.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    p.add_argument("--write-baseline", action="store_true")
    args = p.parse_args()

    report = json.loads(args.report.read_text(encoding="utf-8"))
    if args.write_baseline:
        args.baseline.write_text(
            json.dumps(make_baseline(report), indent=2) + "\n", encoding="utf-8"
        )
        print(f"Baseline written to {args.baseline}")
        return 0

    thresholds = yaml.safe_load(args.thresholds.read_text(encoding="utf-8"))
    baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
    failures = check(report, thresholds, baseline)
    if failures:
        print("EVAL GATE FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("Eval gate passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
