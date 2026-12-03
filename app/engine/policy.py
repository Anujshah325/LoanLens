"""
app/engine/policy.py
--------------------
M11 Policy Engine — pure, deterministic. No I/O, no YAML parsing, no DB.

* `PolicyProfileSpec`: the validated schema of a lender policy profile (M11 §3).
* `Condition` + `evaluate_condition`: the declarative rule grammar (D-019; no eval, ever).
* `evaluate_tier`: findings + metrics + profile → risk tier 1–4 with ordered reasons (M11 §5).

Thresholds live in profiles (R-13); nothing credit-related is hard-coded here except the fixed
severity→tier mapping and the SYSTEM floor (R-12), which are product principles, not policy.
"""

import re
from decimal import Decimal
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.enums import DocumentType, FindingCategory, FindingSource, Severity
from app.engine.catalogue import AI_FINDING_CODES, FINDING_CODES, METRIC_KEYS


class PolicyValidationError(ValueError):
    """A profile is invalid. Raised at load time so a bad profile stops startup (M11 §4)."""


# ---------------------------------------------------------------------------
# Schema building blocks
# ---------------------------------------------------------------------------

_PROFILE_KEY_RE = re.compile(r"^[a-z0-9_]{1,100}$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_MAX_CONDITION_DEPTH = 3

SEVERITY_TIER: dict[Severity, int] = {
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}
_SEVERITY_ORDER = list(SEVERITY_TIER)
SYSTEM_TIER_FLOOR = 3  # R-12: any system failure pushes the case towards human scrutiny.


class _Strict(BaseModel):
    """Profile models reject unknown keys and floats (decimals must be quoted strings)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _no_floats(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, float):
                    raise ValueError(
                        f"'{key}' is an unquoted decimal ({value}). Quote decimals in profiles, "
                        f'e.g. {key}: "{value}", so they stay exact.'
                    )
        return data


class MoneyRange(_Strict):
    min: Decimal = Field(gt=0, decimal_places=2)
    max: Decimal = Field(gt=0, decimal_places=2)

    @model_validator(mode="after")
    def _ordered(self) -> "MoneyRange":
        if self.min > self.max:
            raise ValueError("min must be <= max.")
        return self


class IntRange(_Strict):
    min: int = Field(gt=0)
    max: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> "IntRange":
        if self.min > self.max:
            raise ValueError("min must be <= max.")
        return self


class RequiredDocument(_Strict):
    type: DocumentType
    severity_if_missing: Severity

    @field_validator("type")
    @classmethod
    def _real_type(cls, value: DocumentType) -> DocumentType:
        if value in (DocumentType.UNKNOWN, DocumentType.OTHER):
            raise ValueError("UNKNOWN/OTHER cannot be a required document.")
        return value


class ExtractionSection(_Strict):
    balance_ok_min: Decimal = Field(gt=0, le=1)
    balance_ok_partial_min: Decimal = Field(gt=0, le=1)

    @model_validator(mode="after")
    def _ordered(self) -> "ExtractionSection":
        if self.balance_ok_partial_min > self.balance_ok_min:
            raise ValueError("balance_ok_partial_min must be <= balance_ok_min.")
        return self


class MetricsSection(_Strict):
    analysis_window_months: int = Field(ge=3, le=36)
    min_months_required: int = Field(ge=1, le=36)
    count_cash_deposits_as_revenue: bool
    income_margin_ratio: Decimal = Field(gt=0, le=1)
    emi_min_occurrences: int = Field(ge=2)
    emi_amount_tolerance_pct: Decimal = Field(ge=0, le=100)
    round_trip_days: int = Field(ge=0)
    round_trip_tolerance_pct: Decimal = Field(ge=0, le=100)
    round_trip_min_amount: Decimal = Field(ge=0)
    citation_min_amount: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def _window(self) -> "MetricsSection":
        if self.min_months_required > self.analysis_window_months:
            raise ValueError("min_months_required must be <= analysis_window_months.")
        return self


class TolerancesSection(_Strict):
    declared_revenue_pct: Decimal = Field(ge=0)
    declared_revenue_critical_pct: Decimal = Field(ge=0)
    emi_abs: Decimal = Field(ge=0)
    emi_pct: Decimal = Field(ge=0)
    declared_turnover_pct: Decimal = Field(ge=0)
    gst_bank_ratio_min: Decimal = Field(gt=0)
    gst_bank_ratio_max: Decimal = Field(gt=0)
    itr_gst_pct: Decimal = Field(ge=0)
    financials_gst_pct: Decimal = Field(ge=0)
    # M09 FND_REC_DECLARED_REVENUE_UNDERSTATED (informational). Default = M09 §5.1 value, so
    # existing profile files keep their content hash (D-050).
    declared_revenue_understated_pct: Decimal = Field(default=Decimal("50"), ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> "TolerancesSection":
        if self.declared_revenue_critical_pct < self.declared_revenue_pct:
            raise ValueError("declared_revenue_critical_pct must be >= declared_revenue_pct.")
        if self.gst_bank_ratio_min >= self.gst_bank_ratio_max:
            raise ValueError("gst_bank_ratio_min must be < gst_bank_ratio_max.")
        return self


class LimitsSection(_Strict):
    foir_max: Decimal = Field(gt=0)
    foir_critical: Decimal = Field(gt=0)
    dscr_min: Decimal = Field(gt=0)
    non_operating_credit_ratio_max: Decimal = Field(ge=0, le=1)
    cash_deposit_ratio_max: Decimal = Field(ge=0, le=1)
    bounce_count_medium: int = Field(ge=0)
    bounce_count_high: int = Field(ge=0)
    negative_balance_days_max: int = Field(ge=0)
    abb_to_emi_min: Decimal = Field(ge=0)
    revenue_volatility_max: Decimal = Field(ge=0)
    customer_concentration_max: Decimal = Field(ge=0, le=1)
    unclassified_ratio_max: Decimal = Field(ge=0, le=1)
    dpd_high: int = Field(ge=0)
    dpd_critical: int = Field(ge=0)
    enquiries_6m_max: int = Field(ge=0)
    gst_late_filings_max: int = Field(ge=0)
    # M09 FND_BANK_OWNER_CAPITAL_AS_INFLOW: an owner-capital credit at least this large.
    owner_capital_inflow_min: Decimal = Field(default=Decimal("100000.00"), ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> "LimitsSection":
        if self.foir_critical < self.foir_max:
            raise ValueError("foir_critical must be >= foir_max.")
        if self.bounce_count_high < self.bounce_count_medium:
            raise ValueError("bounce_count_high must be >= bounce_count_medium.")
        if self.dpd_critical < self.dpd_high:
            raise ValueError("dpd_critical must be >= dpd_high.")
        return self


ConditionOp = Literal["gt", "gte", "lt", "lte", "eq", "ne"]


class Condition(_Strict):
    """
    Exactly one of: metric/op/value | finding_code | finding_category |
    finding_severity_at_least | all | any (M11 §3.1). Nesting depth ≤ 3.
    """

    metric: str | None = None
    op: ConditionOp | None = None
    value: Decimal | None = None
    finding_code: str | None = None
    finding_category: FindingCategory | None = None
    finding_severity_at_least: Severity | None = None
    all: list["Condition"] | None = None
    any: list["Condition"] | None = None

    @model_validator(mode="after")
    def _exactly_one_form(self) -> "Condition":
        metric_form = (self.metric, self.op, self.value)
        if any(v is not None for v in metric_form) and not all(v is not None for v in metric_form):
            raise ValueError("A metric condition needs all of: metric, op, value.")
        forms = [
            self.metric is not None,
            self.finding_code is not None,
            self.finding_category is not None,
            self.finding_severity_at_least is not None,
            self.all is not None,
            self.any is not None,
        ]
        if sum(forms) != 1:
            raise ValueError(
                "A condition must use exactly one form: metric/op/value, finding_code, "
                "finding_category, finding_severity_at_least, all, or any."
            )
        if self.metric is not None and self.metric not in METRIC_KEYS:
            raise ValueError(f"Unknown metric '{self.metric}' (not in the M08 catalogue).")
        if self.finding_code is not None and self.finding_code not in FINDING_CODES:
            raise ValueError(f"Unknown finding code '{self.finding_code}' (not in M09).")
        for group in (self.all, self.any):
            if group is not None and not group:
                raise ValueError("all/any must contain at least one condition.")
        return self

    def depth(self) -> int:
        children = (self.all or []) + (self.any or [])
        return 1 + max((c.depth() for c in children), default=0)


class TierRule(_Strict):
    id: str = Field(pattern=r"^R_[A-Z0-9_]{1,76}$")
    description: str | None = None
    when: Condition
    tier_floor: int = Field(ge=1, le=4)

    @model_validator(mode="after")
    def _depth(self) -> "TierRule":
        if self.when.depth() > _MAX_CONDITION_DEPTH:
            raise ValueError(f"Rule '{self.id}': condition nesting deeper than 3.")
        return self


class ReviewSection(_Strict):
    comments_required_from_tier: int = Field(ge=1, le=4)
    sla_hours_by_tier: dict[Literal["1", "2", "3", "4"], int] = Field(default_factory=dict)


class PolicyProfileSpec(_Strict):
    """Validated policy profile (M11 §3). Built from parsed YAML by the policy service."""

    profile_key: str
    version: str
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    currency: Literal["INR"]
    ticket_size: MoneyRange
    tenure_months: IntRange
    default_interest_rate_annual: Decimal = Field(gt=0, lt=1, decimal_places=6)
    required_documents: list[RequiredDocument]
    extraction: ExtractionSection
    metrics: MetricsSection
    tolerances: TolerancesSection
    limits: LimitsSection
    severity_overrides: dict[str, Severity] = Field(default_factory=dict)
    ai_findings: dict[str, Severity] = Field(default_factory=dict)
    tier_rules: list[TierRule] = Field(default_factory=list)
    review: ReviewSection

    @field_validator("profile_key")
    @classmethod
    def _key(cls, value: str) -> str:
        if not _PROFILE_KEY_RE.match(value):
            raise ValueError("profile_key must match ^[a-z0-9_]{1,100}$.")
        return value

    @field_validator("version")
    @classmethod
    def _semver(cls, value: str) -> str:
        if not _SEMVER_RE.match(value):
            raise ValueError("version must be semver MAJOR.MINOR.PATCH, e.g. '1.0.0'.")
        return value

    @model_validator(mode="after")
    def _cross_checks(self) -> "PolicyProfileSpec":
        types = [d.type for d in self.required_documents]
        if len(types) != len(set(types)):
            raise ValueError("required_documents lists a document type more than once.")
        for code in self.severity_overrides:
            if code not in FINDING_CODES:
                raise ValueError(f"severity_overrides: unknown finding code '{code}'.")
        for code in self.ai_findings:
            if code not in AI_FINDING_CODES:
                raise ValueError(f"ai_findings: '{code}' is not an FND_AI_* code.")
        ids = [r.id for r in self.tier_rules]
        if len(ids) != len(set(ids)):
            raise ValueError("tier_rules contain duplicate ids.")
        return self


def validate_profile(data: dict[str, Any], *, source: str = "<profile>") -> PolicyProfileSpec:
    """Validate parsed profile content; raise PolicyValidationError with a readable message."""
    from pydantic import ValidationError

    try:
        return PolicyProfileSpec.model_validate(data)
    except ValidationError as exc:
        lines = [f"Invalid policy profile {source}:"]
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "<root>"
            lines.append(f"  - {loc}: {err['msg']}")
        raise PolicyValidationError("\n".join(lines)) from exc


# ---------------------------------------------------------------------------
# Rule evaluation and tiering
# ---------------------------------------------------------------------------


class FindingLike(Protocol):
    """Anything with these attributes can be tiered (domain Finding, ORM row, test stub)."""

    code: str
    category: FindingCategory | str
    severity: Severity | str
    source: FindingSource | str


_OPS = {
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
}


class _EvalContext:
    def __init__(
        self,
        findings: list[tuple[str, FindingCategory, Severity]],
        metrics: dict[str, Decimal | None],
    ) -> None:
        self.findings = findings
        self.metrics = metrics
        self.not_evaluable: set[str] = set()


def _evaluate(cond: Condition, ctx: _EvalContext) -> bool:
    if cond.metric is not None:
        value = ctx.metrics.get(cond.metric)
        if value is None:
            # M11 §3.1: a missing/None metric makes the condition false (recorded, not fatal).
            ctx.not_evaluable.add(cond.metric)
            return False
        return _OPS[cond.op](Decimal(value), cond.value)  # type: ignore[index]
    if cond.finding_code is not None:
        return any(code == cond.finding_code for code, _, _ in ctx.findings)
    if cond.finding_category is not None:
        return any(cat == cond.finding_category for _, cat, _ in ctx.findings)
    if cond.finding_severity_at_least is not None:
        floor = _SEVERITY_ORDER.index(cond.finding_severity_at_least)
        return any(_SEVERITY_ORDER.index(sev) >= floor for _, _, sev in ctx.findings)
    if cond.all is not None:
        # Evaluate every child (no short-circuit) so not_evaluable is reported completely.
        results = [_evaluate(c, ctx) for c in cond.all]
        return all(results)
    results = [_evaluate(c, ctx) for c in cond.any or []]
    return any(results)


def evaluate_condition(
    cond: Condition,
    *,
    findings: list[FindingLike],
    metrics: dict[str, Decimal | None],
) -> bool:
    """Evaluate one condition against findings (as given, no overrides) and metrics."""
    norm = [(f.code, FindingCategory(f.category), Severity(f.severity)) for f in findings]
    return _evaluate(cond, _EvalContext(norm, metrics))


TierSource = Literal["SEVERITY", "RULE", "SYSTEM"]


class TierReason(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: TierSource
    ref: str  # finding code, rule id, or "NO_FINDINGS"
    tier: int


class TierResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    tier: int = Field(ge=1, le=4)
    reasons: list[TierReason]
    final_severities: list[Severity]  # aligned with the input findings, after overrides
    not_evaluable_metrics: list[str]  # metrics referenced by rules but None/missing


def final_severity(code: str, severity: Severity | str, profile: PolicyProfileSpec) -> Severity:
    """Severity after the profile's overrides (AI codes use `ai_findings`, M10 §4.5)."""
    if code in AI_FINDING_CODES and code in profile.ai_findings:
        return profile.ai_findings[code]
    return profile.severity_overrides.get(code, Severity(severity))


def evaluate_tier(
    findings: list[FindingLike],
    metrics: dict[str, Decimal | None],
    profile: PolicyProfileSpec,
) -> TierResult:
    """
    M11 §5:
      1. apply severity overrides; 2. map severity → tier per finding;
      3. each true tier rule contributes its floor; 4. any SYSTEM finding contributes 3;
      5. tier = max(1, contributions); reasons at the final tier first, then descending.
      6. no findings and no rule fired → tier 1, reason NO_FINDINGS.
    Rules are evaluated against the post-override severities.
    """
    severities = [final_severity(f.code, f.severity, profile) for f in findings]
    norm = [
        (f.code, FindingCategory(f.category), sev)
        for f, sev in zip(findings, severities, strict=True)
    ]

    reasons: list[TierReason] = []
    for (code, category, sev), f in zip(norm, findings, strict=True):
        reasons.append(TierReason(source="SEVERITY", ref=code, tier=SEVERITY_TIER[sev]))
        if FindingSource(f.source) == FindingSource.SYSTEM or category == FindingCategory.SYSTEM:
            reasons.append(TierReason(source="SYSTEM", ref=code, tier=SYSTEM_TIER_FLOOR))

    ctx = _EvalContext(norm, metrics)
    for rule in profile.tier_rules:
        if _evaluate(rule.when, ctx):
            reasons.append(TierReason(source="RULE", ref=rule.id, tier=rule.tier_floor))

    if not reasons:
        reasons = [TierReason(source="SEVERITY", ref="NO_FINDINGS", tier=1)]

    tier = max(1, *(r.tier for r in reasons))
    # Stable sort: final-tier reasons first, then by tier descending; ties keep input order.
    ordered = sorted(reasons, key=lambda r: (r.tier != tier, -r.tier))
    return TierResult(
        tier=tier,
        reasons=ordered,
        final_severities=severities,
        not_evaluable_metrics=sorted(ctx.not_evaluable),
    )


Condition.model_rebuild()
