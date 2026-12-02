"""Unit tests for the pure M11 policy engine (app/engine/policy.py) — P1-03."""

import copy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from app.domain.enums import FindingCategory, FindingSource, Severity
from app.engine.catalogue import FINDING_CATALOGUE, METRIC_KEYS
from app.engine.policy import (
    Condition,
    PolicyValidationError,
    evaluate_condition,
    evaluate_tier,
    final_severity,
    validate_profile,
)

PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"


def _base() -> dict:
    """The shipped example profile as parsed YAML (a fresh copy each time)."""
    return yaml.safe_load((PROFILES_DIR / "working_capital_small.yaml").read_text("utf-8"))


def _spec(**overrides):
    data = _base()
    data.update(overrides)
    return validate_profile(data)


@dataclass
class F:
    """Minimal finding stub satisfying FindingLike."""

    code: str
    severity: Severity = Severity.LOW
    source: FindingSource = FindingSource.RULE

    @property
    def category(self) -> FindingCategory:
        return FINDING_CATALOGUE[self.code][0]


# --- Shipped profiles ------------------------------------------------------------------


@pytest.mark.parametrize("path", sorted(PROFILES_DIR.glob("*.yaml")), ids=lambda p: p.stem)
def test_shipped_profiles_are_valid_and_marked_as_examples(path: Path):
    spec = validate_profile(yaml.safe_load(path.read_text("utf-8")), source=str(path))
    assert "EXAMPLE VALUES" in spec.name  # R-13
    assert spec.profile_key == path.stem


# --- Schema validation (load errors) ---------------------------------------------------


def _invalid(mutate) -> str:
    data = _base()
    mutate(data)
    with pytest.raises(PolicyValidationError) as exc:
        validate_profile(data, source="test.yaml")
    return str(exc.value)


def test_missing_required_section_is_rejected():
    msg = _invalid(lambda d: d.pop("limits"))
    assert "test.yaml" in msg and "limits" in msg


def test_unknown_key_is_rejected():
    assert "foir_maxx" in _invalid(lambda d: d["limits"].__setitem__("foir_maxx", "0.5"))


def test_unquoted_decimal_float_is_rejected_with_hint():
    msg = _invalid(lambda d: d["limits"].__setitem__("foir_max", 0.5))
    assert "Quote decimals" in msg


def test_bad_decimal_string_is_rejected():
    _invalid(lambda d: d["limits"].__setitem__("foir_max", "half"))


def test_unknown_metric_in_rule_is_rejected():
    msg = _invalid(
        lambda d: d["tier_rules"].append(
            {"id": "R_X", "when": {"metric": "made_up", "op": "gt", "value": "1"}, "tier_floor": 3}
        )
    )
    assert "Unknown metric 'made_up'" in msg


def test_unknown_finding_code_is_rejected_in_rules_and_overrides():
    _invalid(
        lambda d: d["tier_rules"].append(
            {"id": "R_X", "when": {"finding_code": "FND_NOPE"}, "tier_floor": 3}
        )
    )
    _invalid(lambda d: d.__setitem__("severity_overrides", {"FND_NOPE": "HIGH"}))


def test_ai_findings_only_accept_ai_codes():
    _invalid(lambda d: d.__setitem__("ai_findings", {"FND_BANK_BOUNCES": "HIGH"}))


def test_condition_nesting_deeper_than_three_is_rejected():
    deep = {"all": [{"any": [{"all": [{"finding_code": "FND_BANK_BOUNCES"}]}]}]}  # depth 4
    msg = _invalid(
        lambda d: d["tier_rules"].append({"id": "R_DEEP", "when": deep, "tier_floor": 3})
    )
    assert "deeper than 3" in msg


def test_condition_with_two_forms_or_partial_metric_is_rejected():
    _invalid(
        lambda d: d["tier_rules"].append(
            {
                "id": "R_TWO",
                "when": {"finding_code": "FND_BANK_BOUNCES", "finding_category": "IDENTITY"},
                "tier_floor": 3,
            }
        )
    )
    _invalid(
        lambda d: d["tier_rules"].append(
            {"id": "R_PART", "when": {"metric": "foir_ratio", "op": "gt"}, "tier_floor": 3}
        )
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["ticket_size"].update(min="9000000.00"),  # min > max
        lambda d: d["limits"].update(foir_critical="0.40"),  # critical < max
        lambda d: d["tolerances"].update(gst_bank_ratio_min="1.50"),  # min >= max
        lambda d: d["extraction"].update(balance_ok_partial_min="0.99"),  # partial > ok
        lambda d: d.update(default_interest_rate_annual="16.5"),  # rate as percentage
        lambda d: d.update(version="1.0"),  # not semver
        lambda d: d.update(profile_key="Working Capital"),  # bad key
        lambda d: d["required_documents"].append(
            {"type": "BANK_STATEMENT", "severity_if_missing": "LOW"}
        ),  # duplicate type
        lambda d: d["tier_rules"].append(copy.deepcopy(d["tier_rules"][0])),  # duplicate id
    ],
)
def test_cross_field_rules_are_enforced(mutate):
    _invalid(mutate)


# --- Condition evaluation -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "value", "metric", "expected"),
    [
        ("gt", "0.50", "0.51", True),
        ("gt", "0.50", "0.50", False),  # strict at the exact threshold
        ("gte", "0.50", "0.50", True),
        ("lt", "6", "5", True),
        ("lt", "6", "6", False),
        ("lte", "6", "6", True),
        ("eq", "3", "3.000", True),
        ("ne", "3", "4", True),
    ],
)
def test_metric_operators(op, value, metric, expected):
    cond = Condition(metric="foir_ratio", op=op, value=Decimal(value))
    assert (
        evaluate_condition(cond, findings=[], metrics={"foir_ratio": Decimal(metric)}) is expected
    )


def test_none_or_missing_metric_makes_condition_false_and_is_reported():
    spec = _spec()  # has R_FOIR_HARD_LIMIT and R_THIN_HISTORY referencing metrics
    result = evaluate_tier([], {"foir_ratio": None}, spec)
    assert result.tier == 1
    assert result.not_evaluable_metrics == ["foir_ratio", "window_months"]


def test_finding_forms_and_all_any():
    findings = [F("FND_BANK_BOUNCES", Severity.MEDIUM)]
    m: dict = {}
    assert evaluate_condition(
        Condition(finding_code="FND_BANK_BOUNCES"), findings=findings, metrics=m
    )
    assert evaluate_condition(
        Condition(finding_category=FindingCategory.BANKING_BEHAVIOUR), findings=findings, metrics=m
    )
    assert evaluate_condition(
        Condition(finding_severity_at_least=Severity.MEDIUM), findings=findings, metrics=m
    )
    assert not evaluate_condition(
        Condition(finding_severity_at_least=Severity.HIGH), findings=findings, metrics=m
    )
    both = Condition.model_validate(
        {"all": [{"finding_code": "FND_BANK_BOUNCES"}, {"finding_category": "IDENTITY"}]}
    )
    either = Condition.model_validate(
        {"any": [{"finding_code": "FND_BANK_BOUNCES"}, {"finding_category": "IDENTITY"}]}
    )
    assert not evaluate_condition(both, findings=findings, metrics=m)
    assert evaluate_condition(either, findings=findings, metrics=m)


# --- Tier computation -------------------------------------------------------------------


def test_no_findings_gives_tier_1_with_no_findings_reason():
    result = evaluate_tier(
        [], {"foir_ratio": Decimal("0.2"), "window_months": Decimal(12)}, _spec()
    )
    assert result.tier == 1
    assert [(r.source, r.ref) for r in result.reasons] == [("SEVERITY", "NO_FINDINGS")]


@pytest.mark.parametrize(
    ("severity", "tier"),
    [(Severity.LOW, 1), (Severity.MEDIUM, 2), (Severity.HIGH, 3), (Severity.CRITICAL, 4)],
)
def test_severity_maps_to_tier(severity, tier):
    result = evaluate_tier([F("FND_BANK_BOUNCES", severity)], {}, _spec(tier_rules=[]))
    assert result.tier == tier


def test_rule_floor_lifts_tier_above_severities():
    metrics = {"foir_ratio": Decimal("0.75"), "window_months": Decimal(12)}
    result = evaluate_tier([F("FND_BANK_REVENUE_VOLATILITY", Severity.LOW)], metrics, _spec())
    assert result.tier == 4
    assert result.reasons[0].source == "RULE" and result.reasons[0].ref == "R_FOIR_HARD_LIMIT"


def test_identity_category_rule_fires():
    result = evaluate_tier([F("FND_ID_NAME_MISMATCH", Severity.HIGH)], {}, _spec())
    assert result.tier == 4
    assert any(r.ref == "R_ANY_IDENTITY_ISSUE" for r in result.reasons)


def test_system_finding_forces_at_least_tier_3_even_if_low():
    finding = F("FND_SYS_AI_REVIEW_FAILED", Severity.LOW, FindingSource.SYSTEM)
    result = evaluate_tier([finding], {}, _spec(tier_rules=[]))
    assert result.tier == 3
    assert ("SYSTEM", "FND_SYS_AI_REVIEW_FAILED") in [(r.source, r.ref) for r in result.reasons]


def test_severity_override_applies_and_rules_see_overridden_severity():
    spec = _spec(
        severity_overrides={"FND_BANK_HIGH_CASH_DEPOSITS": "CRITICAL"},
        tier_rules=[
            {"id": "R_ANY_CRIT", "when": {"finding_severity_at_least": "CRITICAL"}, "tier_floor": 4}
        ],
    )
    result = evaluate_tier([F("FND_BANK_HIGH_CASH_DEPOSITS", Severity.MEDIUM)], {}, spec)
    assert result.final_severities == [Severity.CRITICAL]
    assert result.tier == 4
    assert any(r.ref == "R_ANY_CRIT" for r in result.reasons)


def test_ai_findings_severity_comes_from_profile():
    spec = _spec()
    assert final_severity("FND_AI_GOING_CONCERN", Severity.LOW, spec) == Severity.CRITICAL


def test_reasons_are_ordered_final_tier_first_then_descending():
    findings = [
        F("FND_BANK_REVENUE_VOLATILITY", Severity.LOW),
        F("FND_BANK_BOUNCES", Severity.MEDIUM),
        F("FND_REC_UNDISCLOSED_EMI", Severity.HIGH),
    ]
    result = evaluate_tier(findings, {}, _spec(tier_rules=[]))
    assert result.tier == 3
    assert [r.tier for r in result.reasons] == [3, 2, 1]


# --- Catalogue sanity ---------------------------------------------------------------------


def test_catalogue_codes_follow_naming_convention():
    assert all(code.startswith("FND_") for code in FINDING_CATALOGUE)
    assert all(key == key.lower() for key in METRIC_KEYS)
