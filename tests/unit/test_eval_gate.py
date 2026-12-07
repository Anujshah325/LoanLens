"""EV-07: the CI regression gate must fail on regressions and pass on the baseline."""

import copy

from eval.gate import check, make_baseline

THRESHOLDS = {
    "floors": {"SC-7": "1.00"},
    "max_drop": {"SC-2": "0.03"},
    "required": ["SC-2", "SC-7"],
}


def _report(sc2="0.9300", sc7="1.0000", sha="abc", integrity="verified"):
    return {
        "metadata": {"dataset_sha256": sha, "dataset_integrity": integrity, "git_commit": "x"},
        "summary": {
            "sc_results": [
                {"id": "SC-2", "actual": sc2},
                {"id": "SC-7", "actual": sc7},
            ]
        },
    }


def test_baseline_run_passes():
    base = make_baseline(_report())
    assert check(_report(), THRESHOLDS, base) == []


def test_small_drop_within_allowance_passes():
    base = make_baseline(_report())
    assert check(_report(sc2="0.9000"), THRESHOLDS, base) == []


def test_large_drop_fails():
    base = make_baseline(_report())
    failures = check(_report(sc2="0.8900"), THRESHOLDS, base)
    assert any("SC-2" in f and "baseline" in f for f in failures)


def test_floor_breach_fails():
    base = make_baseline(_report())
    failures = check(_report(sc7="0.9999"), THRESHOLDS, base)
    assert any("SC-7" in f and "floor" in f for f in failures)


def test_missing_required_metric_fails():
    base = make_baseline(_report())
    rep = _report()
    rep["summary"]["sc_results"][1]["actual"] = None
    assert any("SC-7" in f and "missing" in f for f in check(rep, THRESHOLDS, base))


def test_different_dataset_or_modified_files_fail():
    base = make_baseline(_report())
    assert check(_report(sha="other"), THRESHOLDS, base)
    assert check(_report(integrity="modified"), THRESHOLDS, copy.deepcopy(base))
