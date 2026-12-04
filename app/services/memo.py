"""
app/services/memo.py
--------------------
Deterministic Markdown Credit Review Memo generator (M13 §4.3, R-09, R-15).

All monetary figures, ratios, findings, and citations are formatted directly in Python
from computed engine outputs and database records — never LLM-synthesized numbers.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.analysis_repo import AnalysisMetric, AnalysisRun, Finding
from app.repositories.applications_repo import LoanApplication
from app.repositories.decisions_repo import (
    CreditMemo,
    Decision,
    get_latest_memo_for_run,
    insert_credit_memo,
)
from app.repositories.policies_repo import PolicyProfile
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission

logger = logging.getLogger(__name__)

_SEVERITY_SECTIONS: tuple[str, ...] = ("CRITICAL", "HIGH", "MEDIUM", "LOW")

_KEY_METRIC_LABELS: tuple[tuple[str, str, str], ...] = (
    ("window_months", "Analysis Window (Months)", "MONTHS"),
    ("verified_monthly_revenue", "Verified Monthly Revenue", "INR"),
    ("verified_monthly_revenue_median", "Verified Monthly Revenue (Median)", "INR"),
    ("revenue_volatility_ratio", "Revenue Volatility Ratio", "RATIO"),
    ("non_operating_credit_ratio", "Non-Operating Credit Share", "RATIO"),
    ("cash_deposit_ratio", "Cash Deposit Share", "RATIO"),
    ("unclassified_credit_ratio", "Unclassified Credit Share", "RATIO"),
    ("revenue_trend_ratio", "Revenue Trend Ratio", "RATIO"),
    ("detected_emi_total", "Detected Monthly EMIs", "INR"),
    ("detected_emi_count", "Active Detected EMI Series", "COUNT"),
    ("declared_emi_total", "Declared Existing EMIs", "INR"),
    ("bureau_emi_total", "Bureau Monthly EMIs", "INR"),
    ("existing_emi_total_used", "Existing EMI Basis Used", "INR"),
    ("proposed_emi", "Proposed Loan EMI", "INR"),
    ("foir_ratio", "FOIR Ratio", "RATIO"),
    ("bounce_count", "Bounce / Return Count", "COUNT"),
    ("bounce_charge_count", "Bounce Charge Count", "COUNT"),
    ("average_daily_balance", "Average Daily Balance", "INR"),
    ("minimum_balance", "Minimum Balance", "INR"),
    ("negative_balance_days", "Negative Balance Days", "DAYS"),
    ("average_balance_to_emi_ratio", "Average Balance / EMI Ratio", "RATIO"),
    ("round_trip_count", "Potential Round-Trip Pairs", "COUNT"),
    ("round_trip_amount", "Potential Round-Trip Volume", "INR"),
    ("top_customer_concentration_ratio", "Top Counterparty Concentration", "RATIO"),
    ("balance_check_ok_ratio", "Running Balance Pass Share", "RATIO"),
    ("gst_turnover_window_total", "GST Turnover (Aligned Window)", "INR"),
    ("gst_to_bank_ratio", "GST / Bank Ratio", "RATIO"),
    ("gst_filing_gap_count", "GST Filing Gaps", "COUNT"),
    ("gst_late_filing_count", "GST Late Filings", "COUNT"),
    ("itr_latest_turnover", "ITR Latest Turnover", "INR"),
    ("itr_latest_total_income", "ITR Latest Total Income", "INR"),
    ("itr_to_gst_annual_ratio", "ITR / GST Annual Ratio", "RATIO"),
    ("declared_vs_gst_annual_ratio", "Declared / GST Annual Ratio", "RATIO"),
    ("dscr", "DSCR", "RATIO"),
    ("financials_to_gst_revenue_ratio", "Financials / GST Revenue Ratio", "RATIO"),
    ("leverage_ratio", "Leverage Ratio", "RATIO"),
    ("current_ratio", "Current Ratio", "RATIO"),
    ("bureau_max_dpd_12m", "Bureau Max DPD (12m)", "DAYS"),
    ("bureau_active_accounts", "Bureau Active Accounts", "COUNT"),
    ("bureau_enquiries_6m", "Bureau Enquiries (6m)", "COUNT"),
)


def _group_indian_digits(digits: str) -> str:
    """Apply 2-2-3 lakh/crore comma grouping strictly on integer digit strings."""
    if len(digits) <= 3:
        return digits
    last_three = digits[-3:]
    rest = digits[:-3]
    groups: list[str] = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    groups.reverse()
    return f"{','.join(groups)},{last_three}"


def format_inr(value: Decimal | None) -> str:
    """Format a Decimal in Indian Rupee grouping without floats (R-09)."""
    if value is None:
        return "Not computable"
    quantized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    negative = quantized < Decimal("0")
    abs_val = -quantized if negative else quantized
    int_str, frac_str = f"{abs_val:.2f}".split(".", 1)
    prefix = "-₹" if negative else "₹"
    return f"{prefix}{_group_indian_digits(int_str)}.{frac_str}"


def format_pct(ratio: Decimal | None) -> str:
    """Format a decimal ratio as percentage string using Decimal arithmetic only."""
    if ratio is None:
        return "Not computable"
    pct = (ratio * Decimal("100")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{pct}%"


def _format_metric_display(value: Decimal | None, unit: str) -> str:
    if value is None:
        return "Not computable"
    if unit == "INR":
        return format_inr(value)
    if unit == "RATIO":
        return (
            f"{format_pct(value)} ({value.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)})"
        )
    whole = value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return str(int(whole))


def _format_citation(citation: dict[str, Any]) -> str:
    parts: list[str] = []
    page_num = citation.get("page_number")
    if page_num is not None:
        parts.append(f"p.{page_num}")
    txn_id = citation.get("transaction_id")
    if txn_id:
        parts.append(f"txn {str(txn_id)[:8]}")
    field = citation.get("field")
    if field and not parts:
        parts.append(str(field))
    return ", ".join(parts) if parts else "submission"


def _clean_markdown_cell(value: str) -> str:
    """Escape pipe/newline characters inside Markdown table cells."""
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _diff_inr(declared: Decimal | None, verified: Decimal | None) -> str:
    if declared is None or verified is None:
        return "—"
    return format_inr(verified - declared)


@dataclass(frozen=True, slots=True)
class MemoContext:
    """Typed inputs required to render a deterministic Credit Review Memo."""

    application: LoanApplication
    analysis_run: AnalysisRun
    policy_profile: PolicyProfile | None
    submission: Submission | None
    metrics: list[AnalysisMetric]
    findings: list[Finding]
    manifest_entries: list[dict[str, Any]]
    missing_required_documents: list[str]
    unknown_page_numbers: list[int]
    image_only_page_numbers: list[int]
    decision: Decision | None = None
    decider: Reviewer | None = None
    generated_at: datetime | None = None


def render_credit_memo_markdown(ctx: MemoContext) -> str:
    """Render deterministic Credit Review Memo Markdown matching M13 §4.3."""
    app = ctx.application
    run = ctx.analysis_run
    sub = ctx.submission
    timestamp = (ctx.generated_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M:%S UTC")

    ref = app.external_ref or str(app.id)
    profile_key = ctx.policy_profile.profile_key if ctx.policy_profile else app.policy_profile_key
    profile_version = ctx.policy_profile.version if ctx.policy_profile else "—"
    sub_version = f"v{sub.version_no}" if sub else "—"
    checksum_short = sub.set_checksum[:12] if sub and sub.set_checksum else "—"

    aggregate_metrics: dict[str, AnalysisMetric] = {
        m.metric_key: m for m in ctx.metrics if m.period is None
    }

    def _metric_dec(key: str) -> Decimal | None:
        row = aggregate_metrics.get(key)
        return row.value if row is not None else None

    reasons = run.tier_reasons or []
    reason_refs = ", ".join(str(r.get("ref", "POLICY")) for r in reasons[:5]) or "None recorded"
    tier_label = f"Tier {run.risk_tier}" if run.risk_tier is not None else "Pending"

    if ctx.decision is not None:
        decided_date = ctx.decision.decided_at.strftime("%Y-%m-%d %H:%M UTC")
        decider_name = ctx.decider.display_name if ctx.decider else str(ctx.decision.reviewer_id)
        outcome = (
            "APPROVED -> Referred for sanction"
            if ctx.decision.decision == "APPROVED"
            else "REJECTED -> Application rejected"
        )
        decision_line = f"{outcome} by {decider_name} on {decided_date}"
        comments_line = ctx.decision.comments.strip() if ctx.decision.comments else "—"
    else:
        decision_line = "Pending human underwriter decision"
        comments_line = "—"

    verified_rev = _metric_dec("verified_monthly_revenue")
    detected_emi = _metric_dec("detected_emi_total")
    gst_window = _metric_dec("gst_turnover_window_total")
    itr_turnover = _metric_dec("itr_latest_turnover")
    verified_turnover = itr_turnover if itr_turnover is not None else gst_window

    lines: list[str] = [
        f"# Credit Review Memo — {_clean_markdown_cell(app.business_name)}",
        "",
        (
            f"Application: `{ref}` · Profile: `{profile_key} v{profile_version}` · "
            f"Submission {sub_version} (`{checksum_short}`)"
        ),
        f"Prepared: {timestamp} · Analysis run: `{run.id}`",
        "",
        "## Summary",
        f"- **Risk tier:** {tier_label} — {reason_refs}",
        f"- **Decision:** {decision_line}",
        f"- **Underwriter comments:** {comments_line}",
        "",
        "## Declared vs verified",
        "| Item | Declared | Verified | Difference |",
        "|---|---|---|---|",
        (
            f"| Monthly Revenue | {format_inr(app.declared_monthly_revenue)} | "
            f"{format_inr(verified_rev)} | "
            f"{_diff_inr(app.declared_monthly_revenue, verified_rev)} |"
        ),
        (
            f"| Existing Monthly EMIs | {format_inr(app.declared_existing_emi_total)} | "
            f"{format_inr(detected_emi)} | "
            f"{_diff_inr(app.declared_existing_emi_total, detected_emi)} |"
        ),
    ]

    if app.declared_annual_turnover is not None or verified_turnover is not None:
        lines.append(
            f"| Annual Turnover / GST Window | {format_inr(app.declared_annual_turnover)} | "
            f"{format_inr(verified_turnover)} | "
            f"{_diff_inr(app.declared_annual_turnover, verified_turnover)} |"
        )

    lines.extend(["", "## Key metrics", "| Metric | Value |", "|---|---|"])
    rendered_metric = False
    for key, label, unit in _KEY_METRIC_LABELS:
        if key not in aggregate_metrics:
            continue
        rendered_metric = True
        row = aggregate_metrics[key]
        lines.append(f"| {label} | {_format_metric_display(row.value, unit)} |")
    if not rendered_metric:
        lines.append("| Metrics | None computed for this analysis run |")

    lines.extend(["", "## Findings"])
    severity_rank = {sev: idx for idx, sev in enumerate(_SEVERITY_SECTIONS)}
    ordered_findings = sorted(
        ctx.findings,
        key=lambda f: (severity_rank.get(f.severity, 99), f.created_at, str(f.id)),
    )
    by_sev: dict[str, list[Finding]] = {sev: [] for sev in _SEVERITY_SECTIONS}
    for finding in ordered_findings:
        by_sev.setdefault(finding.severity, []).append(finding)

    if not ordered_findings:
        lines.append("No deterministic, qualitative, or system findings recorded.")
    else:
        for sev in _SEVERITY_SECTIONS:
            group = by_sev.get(sev, [])
            if not group:
                continue
            lines.extend(["", f"### {sev}"])
            for finding in group:
                citations = finding.citations or []
                ev_str = "; ".join(_format_citation(c) for c in citations) or "manifest"
                lines.append(
                    f"- **{finding.title}** (`{finding.code}`) — {finding.description} — "
                    f"Evidence: {ev_str}"
                )

    lines.extend(["", "## Documents received"])
    if ctx.manifest_entries:
        lines.extend(
            [
                "| Document Type | Source File | Pages | Method | Extraction |",
                "|---|---|---|---|---|",
            ]
        )
        for entry in ctx.manifest_entries:
            src = _clean_markdown_cell(str(entry.get("source_filename") or "—"))
            pages_str = f"p.{entry.get('page_start')}–{entry.get('page_end')}"
            lines.append(
                f"| {entry.get('doc_type')} | {src} | {pages_str} | "
                f"{entry.get('text_method')} | {entry.get('extraction_status')} |"
            )
    else:
        lines.append("No extracted documents recorded in submission manifest.")

    if ctx.missing_required_documents:
        lines.append(
            f"- **Missing required documents:** {', '.join(ctx.missing_required_documents)}"
        )
    if ctx.unknown_page_numbers:
        lines.append(
            f"- **Unclassified pages (UNKNOWN):** "
            f"{', '.join(f'p.{n}' for n in ctx.unknown_page_numbers)}"
        )
    if ctx.image_only_page_numbers:
        lines.append(
            f"- **Image-only pages:** {', '.join(f'p.{n}' for n in ctx.image_only_page_numbers)}"
        )

    prompts_summary = (
        ", ".join(f"{k}={v}" for k, v in sorted((run.prompt_versions or {}).items())) or "none"
    )
    model_summary = (
        " / ".join(p for p in (run.llm_provider, run.llm_model) if p) or "deterministic-only"
    )
    lines.extend(
        [
            "",
            "## Method",
            (
                f"Numbers computed deterministically by LoanLens engine. "
                f"LLM runtime: `{model_summary}`; prompt versions: `{prompts_summary}`."
            ),
        ]
    )

    return "\n".join(lines).strip() + "\n"


def hash_memo_markdown(markdown: str) -> str:
    """Return SHA-256 hex digest of canonical credit memo Markdown."""
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()


async def persist_credit_memo(
    db: AsyncSession,
    *,
    ctx: MemoContext,
    decision_id: uuid.UUID | None,
) -> CreditMemo:
    """Render and persist a CreditMemo row (incrementing version per run). Does not commit."""
    latest = await get_latest_memo_for_run(db, ctx.analysis_run.id)
    next_version = (latest.version + 1) if latest is not None else 1
    now = ctx.generated_at or datetime.now(UTC)
    markdown = render_credit_memo_markdown(ctx)
    memo = CreditMemo(
        id=uuid.uuid4(),
        application_id=ctx.application.id,
        analysis_run_id=ctx.analysis_run.id,
        decision_id=decision_id,
        version=next_version,
        content_markdown=markdown,
        content_hash=hash_memo_markdown(markdown),
        prompt_version=None,
        generated_at=now,
    )
    return await insert_credit_memo(db, memo)
