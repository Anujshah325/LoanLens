"""
app/engine/reconciliation.py
----------------------------
M09 reconciliation, Phase-1 codes: declared vs proven, banking behaviour, policy limits,
completeness/document quality and basic identity. Pure: inputs in, findings out (no DB/LLM).

Rules: thresholds come from the policy profile (R-13) and are strict (`>`/`<`); every finding
cites evidence (R-10) — document + page (+ transaction) or, for things that are absent, a
`field`; wording is neutral (R-15); severities include the profile's overrides.
"""

import difflib
import re
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.domain.enums import DocumentType, FindingCategory, FindingSource, Severity, TxnCategory
from app.engine.catalogue import FINDING_CATALOGUE
from app.engine.finding_templates import TEMPLATES, inr, pct
from app.engine.inputs import ClassifiedTxn, Metric
from app.engine.metrics import NON_OPERATING
from app.engine.policy import PolicyProfileSpec, final_severity

MAX_TXN_CITATIONS = 20
MAX_REVENUE_TXN_CITATIONS = 10
UNKNOWN_PAGES_MEDIUM_SHARE = Decimal("0.10")
NAME_MATCH_MIN = 0.8


# --- inputs / outputs ----------------------------------------------------------------------


@dataclass(frozen=True)
class FindingCitation:
    """Evidence pointer. Either a page (document_id + page_number, optionally transaction_id)
    or, for something absent/unplaced (missing document, skipped file), a `field`."""

    document_id: uuid.UUID | None = None
    page_number: int | None = None
    transaction_id: uuid.UUID | None = None
    field: str | None = None
    file_id: uuid.UUID | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            k: (str(v) if isinstance(v, uuid.UUID) else v)
            for k, v in (
                ("document_id", self.document_id),
                ("page_number", self.page_number),
                ("transaction_id", self.transaction_id),
                ("field", self.field),
                ("file_id", self.file_id),
            )
            if v is not None
        }


@dataclass(frozen=True)
class RuleFinding:
    code: str
    category: FindingCategory
    severity: Severity
    source: FindingSource
    title: str
    description: str
    citations: tuple[FindingCitation, ...]
    values: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentInfo:
    document_id: uuid.UUID
    file_id: uuid.UUID
    doc_type: DocumentType
    page_start: int
    page_end: int
    extraction_status: str
    declared_doc_type: DocumentType | None = None
    type_verified: bool | None = None
    summary: dict[str, Any] = field(default_factory=dict)  # documents.extraction_summary


@dataclass(frozen=True)
class ObservedIdentity:
    id_type: str  # "PAN" | "GSTIN"
    value: str
    document_id: uuid.UUID
    page_number: int


@dataclass(frozen=True)
class ApplicantFacts:
    business_name: str
    applicant_name: str
    declared_monthly_revenue: Decimal
    declared_existing_emi_total: Decimal
    declared_pan: str | None = None
    declared_gstin: str | None = None


@dataclass(frozen=True)
class ReconciliationInput:
    applicant: ApplicantFacts
    metrics: dict[str, Metric]  # aggregates (period None) by key
    transactions: list[ClassifiedTxn]
    documents: list[DocumentInfo]
    total_pages: int = 0
    missing_required_documents: list[DocumentType] = field(default_factory=list)
    unknown_page_numbers: list[int] = field(default_factory=list)
    image_only_page_numbers: list[int] = field(default_factory=list)
    vision_page_numbers: list[int] = field(default_factory=list)
    low_legibility_vision_pages: list[int] = field(default_factory=list)
    duplicate_file_ids: list[uuid.UUID] = field(default_factory=list)
    invalid_files: list[tuple[uuid.UUID, str]] = field(default_factory=list)  # (file_id, code)
    identities: list[ObservedIdentity] = field(default_factory=list)


# --- helpers -------------------------------------------------------------------------------


class _Builder:
    def __init__(self, inp: ReconciliationInput, profile: PolicyProfileSpec) -> None:
        self.inp = inp
        self.profile = profile
        self.findings: list[RuleFinding] = []
        self.txn_by_id = {t.id: t for t in inp.transactions}
        self.banks = sorted(
            (d for d in inp.documents if d.doc_type == DocumentType.BANK_STATEMENT),
            key=lambda d: d.page_start,
        )

    def metric(self, key: str) -> Decimal | None:
        m = self.inp.metrics.get(key)
        return m.value if m is not None else None

    def details(self, key: str) -> dict[str, Any]:
        m = self.inp.metrics.get(key)
        return m.details if m is not None else {}

    def add(
        self,
        code: str,
        citations: list[FindingCitation],
        values: dict[str, Any],
        severity: Severity | None = None,
        **text: Any,
    ) -> None:
        category, default = FINDING_CATALOGUE[code]
        title, template = TEMPLATES[code]
        if not citations:  # R-10: never a finding without evidence
            citations = [FindingCitation(field="manifest")]
        self.findings.append(
            RuleFinding(
                code=code,
                category=category,
                severity=final_severity(code, severity or default, self.profile),
                source=FindingSource.RULE,
                title=title,
                description=template.format(**{**values, **text}),
                citations=tuple(_dedupe(citations)),
                values={k: str(v) for k, v in values.items() if v is not None},
            )
        )

    # citation helpers
    def statement_pages(self) -> list[FindingCitation]:
        return [FindingCitation(d.document_id, d.page_start) for d in self.banks]

    def txn_citations(self, ids: list[Any]) -> list[FindingCitation]:
        out = []
        for raw in ids:
            t = self.txn_by_id.get(uuid.UUID(str(raw)))
            if t is not None:
                out.append(FindingCitation(t.document_id, t.page_number, t.id))
        return out[:MAX_TXN_CITATIONS]

    def largest(
        self, categories: frozenset[TxnCategory], limit: int, min_amount: Decimal | None = None
    ) -> list[FindingCitation]:
        window = self.details("window_months")
        start, end = window.get("window_start"), window.get("window_end")
        rows = [
            t
            for t in self.inp.transactions
            if t.is_credit
            and t.category in categories
            and (start is None or str(t.txn_date) >= start)
            and (end is None or str(t.txn_date) <= end)
        ]
        big = [t for t in rows if min_amount is None or t.amount >= min_amount] or rows
        big.sort(key=lambda t: t.amount, reverse=True)
        return [FindingCitation(t.document_id, t.page_number, t.id) for t in big[:limit]]

    def page_citation(self, page: int) -> FindingCitation:
        for d in self.inp.documents:
            if d.page_start <= page <= d.page_end:
                return FindingCitation(d.document_id, page)
        return FindingCitation(field="submission_pages", page_number=page)


def _dedupe(citations: list[FindingCitation]) -> list[FindingCitation]:
    seen: set[FindingCitation] = set()
    return [c for c in citations if not (c in seen or seen.add(c))]


def _diff_pct(observed: Decimal, declared: Decimal) -> Decimal | None:
    return (observed - declared) / declared * 100 if declared > 0 else None


_NAME_NOISE = re.compile(
    r"\b(?:M/S|MS|MESSRS|PVT|PRIVATE|LTD|LIMITED|LLP|CO|COMPANY|AND|THE|PROP|PROPRIETOR)\b"
)


def normalise_name(value: str) -> str:
    s = value.upper().replace("&", " AND ").replace("M/S", " ")
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    return " ".join(_NAME_NOISE.sub(" ", s).split())


def name_similarity(a: str, b: str) -> float:
    na, nb = normalise_name(a), normalise_name(b)
    return difflib.SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0


# --- rule groups ---------------------------------------------------------------------------


def _declared_vs_proven(b: _Builder) -> None:
    tol = b.profile.tolerances
    a = b.inp.applicant
    verified = b.metric("verified_monthly_revenue")
    months = b.metric("window_months")
    if verified is not None:
        declared = a.declared_monthly_revenue
        diff = _diff_pct(verified, declared)
        cites = b.statement_pages() + b.largest(
            frozenset({TxnCategory.OPERATING_REVENUE}), MAX_REVENUE_TXN_CITATIONS
        )
        values = {
            "declared": declared,
            "observed": verified.quantize(Decimal("0.01")),
            "difference": (verified - declared).quantize(Decimal("0.01")),
            "difference_pct": diff.quantize(Decimal("0.1")) if diff is not None else None,
            "window_months": months,
        }
        text = {"declared": inr(declared), "observed": inr(verified)}
        if diff is not None and -diff > tol.declared_revenue_pct:
            critical = -diff > tol.declared_revenue_critical_pct
            b.add(
                "FND_REC_DECLARED_REVENUE_MISMATCH",
                cites,
                {**values, "tolerance": tol.declared_revenue_pct},
                Severity.CRITICAL if critical else Severity.HIGH,
                **text,
            )
        elif (diff is not None and diff > tol.declared_revenue_understated_pct) or (
            declared == 0 and verified > 0
        ):
            b.add(
                "FND_REC_DECLARED_REVENUE_UNDERSTATED",
                cites,
                {**values, "tolerance": tol.declared_revenue_understated_pct},
                **text,
                difference_pct=values["difference_pct"] or "declared as zero",
            )

    detected = b.metric("detected_emi_total")
    if detected is not None:
        declared_emi = a.declared_existing_emi_total
        gap = detected - declared_emi
        if gap > tol.emi_abs and (declared_emi == 0 or gap / declared_emi * 100 > tol.emi_pct):
            series = [s for s in b.details("detected_emi_total").get("series", []) if s["active"]]
            ids = [i for s in series for i in s["transaction_ids"]]
            b.add(
                "FND_REC_UNDISCLOSED_EMI",
                b.txn_citations(ids) or b.statement_pages(),
                {
                    "declared": declared_emi,
                    "observed": detected,
                    "difference": gap,
                    "difference_pct": _diff_pct(detected, declared_emi),
                    "tolerance": f"{tol.emi_abs} and {tol.emi_pct}%",
                    "series_count": len(series),
                },
                declared=inr(declared_emi),
                observed=inr(detected),
            )


def _banking(b: _Builder) -> None:
    lim, met = b.profile.limits, b.profile.metrics
    ratio = b.metric("non_operating_credit_ratio")
    if ratio is not None and ratio > lim.non_operating_credit_ratio_max:
        b.add(
            "FND_BANK_HIGH_NON_OPERATING_CREDITS",
            b.largest(NON_OPERATING, MAX_TXN_CITATIONS, met.citation_min_amount),
            {"observed": ratio, "limit": lim.non_operating_credit_ratio_max},
            observed_pct=pct(ratio),
            limit_pct=pct(lim.non_operating_credit_ratio_max),
        )

    for code, category, threshold in (
        (
            "FND_BANK_OWNER_CAPITAL_AS_INFLOW",
            TxnCategory.OWNER_CAPITAL,
            lim.owner_capital_inflow_min,
        ),
        ("FND_BANK_LOAN_DISBURSAL_INFLOW", TxnCategory.LOAN_DISBURSAL, Decimal("0")),
    ):
        window = b.details("window_months")
        start, end = window.get("window_start"), window.get("window_end")
        hits = [
            t
            for t in b.inp.transactions
            if t.is_credit
            and t.category == category
            and t.amount >= threshold
            and t.amount > 0
            and (start is None or start <= str(t.txn_date) <= end)
        ]
        if hits:
            total = sum((t.amount for t in hits), Decimal("0"))
            b.add(
                code,
                [FindingCitation(t.document_id, t.page_number, t.id) for t in hits][
                    :MAX_TXN_CITATIONS
                ],
                {"count": len(hits), "observed": total, "threshold": threshold},
                count=len(hits),
                total=inr(total),
                threshold=inr(threshold),
            )

    cash = b.metric("cash_deposit_ratio")
    if cash is not None and cash > lim.cash_deposit_ratio_max:
        b.add(
            "FND_BANK_HIGH_CASH_DEPOSITS",
            b.largest(
                frozenset({TxnCategory.CASH_DEPOSIT}), MAX_TXN_CITATIONS, met.citation_min_amount
            ),
            {"observed": cash, "limit": lim.cash_deposit_ratio_max},
            observed_pct=pct(cash),
            limit_pct=pct(lim.cash_deposit_ratio_max),
        )

    bounces = b.metric("bounce_count")
    if bounces is not None and bounces >= lim.bounce_count_medium and bounces > 0:
        high = bounces >= lim.bounce_count_high
        b.add(
            "FND_BANK_BOUNCES",
            b.txn_citations(b.details("bounce_count").get("transaction_ids", [])),
            {
                "count": int(bounces),
                "limit_medium": lim.bounce_count_medium,
                "limit_high": lim.bounce_count_high,
            },
            Severity.HIGH if high else Severity.MEDIUM,
            count=int(bounces),
        )

    trips = b.metric("round_trip_count")
    if trips is not None and trips >= 1:
        pairs = b.details("round_trip_count").get("pairs", [])
        b.add(
            "FND_BANK_ROUND_TRIPPING",
            b.txn_citations([i for pair in pairs for i in pair]),
            {"count": int(trips), "observed": b.metric("round_trip_amount")},
            count=int(trips),
            days=met.round_trip_days,
            total=inr(b.metric("round_trip_amount") or Decimal("0")),
        )

    negative = b.metric("negative_balance_days")
    if negative is not None and negative > lim.negative_balance_days_max:
        b.add(
            "FND_BANK_NEGATIVE_BALANCE_DAYS",
            b.statement_pages(),
            {"count": int(negative), "limit": lim.negative_balance_days_max},
            count=int(negative),
            limit=lim.negative_balance_days_max,
        )

    abb_ratio = b.metric("average_balance_to_emi_ratio")
    if abb_ratio is not None and abb_ratio < lim.abb_to_emi_min:
        abb = b.metric("average_daily_balance") or Decimal("0")
        emi_total = (b.metric("existing_emi_total_used") or Decimal("0")) + (
            b.metric("proposed_emi") or Decimal("0")
        )
        b.add(
            "FND_BANK_LOW_AVERAGE_BALANCE",
            b.statement_pages(),
            {
                "observed": abb_ratio,
                "limit": lim.abb_to_emi_min,
                "average_daily_balance": abb.quantize(Decimal("0.01")),
            },
            observed=inr(abb),
            ratio=abb_ratio.quantize(Decimal("0.01")),
            emi_total=inr(emi_total),
            limit=lim.abb_to_emi_min,
        )

    volatility = b.metric("revenue_volatility_ratio")
    if volatility is not None and volatility > lim.revenue_volatility_max:
        b.add(
            "FND_BANK_REVENUE_VOLATILITY",
            b.statement_pages(),
            {"observed": volatility, "limit": lim.revenue_volatility_max},
            observed=volatility.quantize(Decimal("0.01")),
            limit=lim.revenue_volatility_max,
        )

    concentration = b.metric("top_customer_concentration_ratio")
    if concentration is not None and concentration > lim.customer_concentration_max:
        top = b.details("top_customer_concentration_ratio").get("counterparty_key")
        rows = [
            t
            for t in b.inp.transactions
            if t.is_credit
            and t.category == TxnCategory.OPERATING_REVENUE
            and t.counterparty_key == top
        ]
        rows.sort(key=lambda t: t.amount, reverse=True)
        b.add(
            "FND_BANK_CUSTOMER_CONCENTRATION",
            [
                FindingCitation(t.document_id, t.page_number, t.id)
                for t in rows[:MAX_REVENUE_TXN_CITATIONS]
            ]
            or b.statement_pages(),
            {
                "observed": concentration,
                "limit": lim.customer_concentration_max,
                "counterparty_key": top,
            },
            observed_pct=pct(concentration),
            limit_pct=pct(lim.customer_concentration_max),
        )

    months = b.metric("window_months")
    if months is not None and months < met.min_months_required:
        b.add(
            "FND_BANK_INSUFFICIENT_HISTORY",
            b.statement_pages() or [FindingCitation(field="manifest")],
            {"observed": int(months), "limit": met.min_months_required},
            observed=int(months),
            limit=met.min_months_required,
        )

    for doc in b.banks:
        for issue in doc.summary.get("issues", []):
            if issue.get("code") == "PERIOD_GAP":
                b.add(
                    "FND_BANK_PERIOD_GAP",
                    [FindingCitation(doc.document_id, issue.get("page_number") or doc.page_start)],
                    {"document_id": doc.document_id},
                    message=issue.get("message", "Statements do not cover a continuous period."),
                )


def _policy(b: _Builder) -> None:
    lim = b.profile.limits
    foir = b.metric("foir_ratio")
    if foir is None:
        reason = b.details("foir_ratio").get("reason") or b.details("window_months").get(
            "reason", "unknown"
        )
        b.add(
            "FND_POL_INCOME_NOT_COMPUTABLE",
            b.statement_pages() or [FindingCitation(field="manifest")],
            {"reason": reason},
            reason=str(reason).replace("_", " "),
        )
        return
    if foir > lim.foir_max:
        details = b.details("foir_ratio")
        emi_ids = [
            i
            for s in b.details("detected_emi_total").get("series", [])
            if s["active"]
            for i in s["transaction_ids"]
        ]
        b.add(
            "FND_POL_FOIR_EXCEEDED",
            b.statement_pages() + b.txn_citations(emi_ids),
            {"observed": foir, "limit": lim.foir_max, "critical_limit": lim.foir_critical},
            Severity.CRITICAL if foir > lim.foir_critical else Severity.HIGH,
            obligations=inr(Decimal(details.get("numerator", "0"))),
            income=inr(Decimal(details.get("denominator", "0"))),
            observed_pct=pct(foir),
            limit_pct=pct(lim.foir_max),
        )


def _identity(b: _Builder) -> None:
    a = b.inp.applicant
    declared_pan = (a.declared_pan or "").upper() or None
    declared_gstin = (a.declared_gstin or "").upper() or None
    seen: set[tuple[str, str]] = set()
    for ident in b.inp.identities:
        value = ident.value.upper()
        pan = (
            value if ident.id_type == "PAN" else (value[2:12] if ident.id_type == "GSTIN" else None)
        )
        if declared_pan and pan and pan != declared_pan and ("PAN", pan) not in seen:
            seen.add(("PAN", pan))
            b.add(
                "FND_ID_PAN_MISMATCH",
                [FindingCitation(ident.document_id, ident.page_number, field=ident.id_type)],
                {"declared": declared_pan, "observed": pan},
                declared=declared_pan,
                observed=pan,
            )
        if (
            ident.id_type == "GSTIN"
            and declared_gstin
            and value != declared_gstin
            and ("GSTIN", value) not in seen
        ):
            seen.add(("GSTIN", value))
            b.add(
                "FND_ID_GSTIN_MISMATCH",
                [FindingCitation(ident.document_id, ident.page_number, field="GSTIN")],
                {"declared": declared_gstin, "observed": value},
                declared=declared_gstin,
                observed=value,
            )

    for doc in b.banks:
        holder = doc.summary.get("account_holder")
        if not holder or doc.extraction_status not in ("EXTRACTED", "PARTIAL"):
            continue
        similarity = max(
            name_similarity(holder, a.business_name), name_similarity(holder, a.applicant_name)
        )
        if similarity < NAME_MATCH_MIN:
            b.add(
                "FND_ID_NAME_MISMATCH",
                [FindingCitation(doc.document_id, doc.page_start, field="account_holder")],
                {
                    "observed": holder,
                    "business_name": a.business_name,
                    "applicant_name": a.applicant_name,
                    "similarity": f"{similarity:.2f}",
                },
                observed=holder,
                business_name=a.business_name,
                applicant_name=a.applicant_name,
                similarity=f"{similarity:.2f}",
            )


def _completeness(b: _Builder) -> None:
    inp, profile = b.inp, b.profile
    severity_of = {d.type: d.severity_if_missing for d in profile.required_documents}
    for doc_type in inp.missing_required_documents:
        b.add(
            "FND_DOC_MISSING_REQUIRED",
            [FindingCitation(field="manifest")],
            {"doc_type": doc_type},
            severity_of.get(doc_type, Severity.HIGH),
        )

    if inp.unknown_page_numbers:
        share = Decimal(len(inp.unknown_page_numbers)) / Decimal(max(inp.total_pages, 1))
        b.add(
            "FND_DOC_UNKNOWN_PAGES",
            [b.page_citation(p) for p in inp.unknown_page_numbers[:MAX_TXN_CITATIONS]],
            {"count": len(inp.unknown_page_numbers), "total": inp.total_pages},
            Severity.MEDIUM if share > UNKNOWN_PAGES_MEDIUM_SHARE else Severity.LOW,
        )
    if inp.image_only_page_numbers:
        b.add(
            "FND_DOC_IMAGE_ONLY_PAGES",
            [b.page_citation(p) for p in inp.image_only_page_numbers[:MAX_TXN_CITATIONS]],
            {"count": len(inp.image_only_page_numbers)},
        )
    if inp.vision_page_numbers:
        b.add(
            "FND_DOC_VISION_TRANSCRIBED",
            [b.page_citation(p) for p in inp.vision_page_numbers[:MAX_TXN_CITATIONS]],
            {"count": len(inp.vision_page_numbers)},
        )
    if inp.low_legibility_vision_pages:
        b.add(
            "FND_DOC_VISION_LOW_LEGIBILITY",
            [b.page_citation(p) for p in inp.low_legibility_vision_pages[:MAX_TXN_CITATIONS]],
            {"count": len(inp.low_legibility_vision_pages)},
        )
    for doc in inp.documents:
        if doc.type_verified is False:
            mismatch = doc.summary.get("mismatch")
            b.add(
                "FND_DOC_TYPE_MISMATCH",
                [FindingCitation(doc.document_id, doc.page_start)],
                {
                    "declared": doc.declared_doc_type,
                    "observed": doc.doc_type,
                    "mismatch": mismatch or "WHOLE_FILE",
                },
                Severity.MEDIUM if mismatch == "EXTRA_DOCUMENT" else Severity.HIGH,
                mismatch="the file also contains another document"
                if mismatch == "EXTRA_DOCUMENT"
                else "the whole file",
            )
    for file_id in inp.duplicate_file_ids:
        b.add(
            "FND_DOC_DUPLICATE_FILE",
            [FindingCitation(field="submission_files", file_id=file_id)],
            {"file_id": file_id},
        )
    for file_id, failure_code in inp.invalid_files:
        b.add(
            "FND_DOC_FILE_INVALID",
            [FindingCitation(field="submission_files", file_id=file_id)],
            {"file_id": file_id, "failure_code": failure_code},
        )

    for doc in inp.documents:
        if doc.extraction_status not in ("PARTIAL", "FAILED"):
            continue
        issues = doc.summary.get("issues", [])
        pages = sorted({i["page_number"] for i in issues if i.get("page_number")}) or [
            doc.page_start
        ]
        detail = doc.summary.get("balance_ok_ratio")
        detail = (
            f"balance check {pct(Decimal(detail))}% of rows"
            if detail
            else (", ".join(sorted({i["code"] for i in issues})) or "not checkable")
        )
        b.add(
            "FND_DOC_EXTRACTION_PARTIAL"
            if doc.extraction_status == "PARTIAL"
            else "FND_DOC_EXTRACTION_FAILED",
            [FindingCitation(doc.document_id, p) for p in pages[:MAX_TXN_CITATIONS]],
            {
                "document_id": doc.document_id,
                "doc_type": doc.doc_type,
                "extraction_status": doc.extraction_status,
            },
            pages=f"{doc.page_start}-{doc.page_end}",
            detail=detail,
        )

    ratio = b.metric("balance_check_ok_ratio")
    if ratio is not None and ratio < profile.extraction.balance_ok_min:
        pages = [
            FindingCitation(doc.document_id, i.get("page_number") or doc.page_start)
            for doc in b.banks
            for i in doc.summary.get("issues", [])
            if i.get("code") == "BALANCE_CHECK_FAILED"
        ]
        b.add(
            "FND_DOC_BALANCE_CHECK_FAILURES",
            pages or b.statement_pages(),
            {"observed": ratio, "limit": profile.extraction.balance_ok_min},
            observed_pct=pct(ratio),
            limit_pct=pct(profile.extraction.balance_ok_min),
        )

    unclassified = b.metric("unclassified_credit_ratio")
    if unclassified is not None and unclassified > profile.limits.unclassified_ratio_max:
        b.add(
            "FND_DOC_HIGH_UNCLASSIFIED",
            b.largest(
                frozenset({TxnCategory.UNCLASSIFIED}),
                MAX_TXN_CITATIONS,
                profile.metrics.citation_min_amount,
            ),
            {"observed": unclassified, "limit": profile.limits.unclassified_ratio_max},
            observed_pct=pct(unclassified),
            limit_pct=pct(profile.limits.unclassified_ratio_max),
        )


def reconcile(inp: ReconciliationInput, profile: PolicyProfileSpec) -> list[RuleFinding]:
    """All Phase-1 rule findings for one analysis run (M09 §5)."""
    b = _Builder(inp, profile)
    _declared_vs_proven(b)
    _banking(b)
    _policy(b)
    _identity(b)
    _completeness(b)
    return b.findings
