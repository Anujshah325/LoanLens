"""
app/domain/models.py
--------------------
Pure Pydantic v2 domain models for LoanLens (DATA_MODEL.md, CODING_STANDARDS.md §2 & §4).
No I/O, FastAPI, SQLAlchemy, boto3, LangChain, or Celery imports allowed here.
"""

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    ClassificationMethod,
    DecisionType,
    DocumentType,
    ExtractionStatus,
    FindingCategory,
    FindingSource,
    MetricUnit,
    ReviewerRole,
    Severity,
    SubmissionFileStatus,
    SubmissionStatus,
    TextMethod,
    TxnCategory,
    TxnDirection,
)

PAN_REGEX = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


class DomainModel(BaseModel):
    """Base domain model enforcing ORM attribute mapping."""

    model_config = ConfigDict(from_attributes=True)


# NUL and other C0 control characters (tab, newline and carriage return are allowed). Postgres
# TEXT cannot store NUL at all, so letting one through turns a bad request into a 500.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MAX_TENURE_MONTHS = 600  # 50 years: a sanity bound, not a credit policy (policies set their own)


def reject_control_chars(value: Any) -> Any:
    """Raise ValueError if any string inside `value` (recursively) has a control character."""
    if isinstance(value, str):
        if _CONTROL_CHARS_RE.search(value):
            raise ValueError("must not contain control characters (e.g. NUL).")
    elif isinstance(value, dict):
        for item in value.values():
            reject_control_chars(item)
    elif isinstance(value, list | tuple):
        for item in value:
            reject_control_chars(item)
    return value


class SafeInputModel(BaseModel):
    """Request body base: every string field is checked for control characters."""

    @model_validator(mode="before")
    @classmethod
    def _no_control_chars(cls, data: Any) -> Any:
        return reject_control_chars(data)


class DomainInputModel(SafeInputModel):
    """Base input domain model rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid")


class Citation(DomainInputModel):
    """Resolvable evidence pointer for a finding or memo claim (DATA_MODEL.md §5, R-10)."""

    document_id: uuid.UUID
    page_number: int = Field(ge=1)
    transaction_id: uuid.UUID | None = None
    field: str | None = None
    quote: str | None = Field(default=None, max_length=200)


class FindingValues(DomainInputModel):
    """String-formatted numeric comparison details on a finding (DATA_MODEL.md §5)."""

    declared: str | None = None
    observed: str | None = None
    difference: str | None = None
    difference_pct: str | None = None
    tolerance: str | None = None


class ReviewerDomain(DomainModel):
    id: uuid.UUID
    display_name: str
    email: str | None = None
    role: ReviewerRole
    is_active: bool
    created_at: datetime
    last_used_at: datetime | None = None
    deactivated_at: datetime | None = None


class PolicyProfileDomain(DomainModel):
    id: uuid.UUID
    profile_key: str
    version: str
    name: str
    content: dict[str, Any]
    content_hash: str
    is_active: bool
    loaded_at: datetime


_MONEY_FIELDS = (
    "requested_amount",
    "declared_monthly_revenue",
    "declared_annual_turnover",
    "declared_existing_emi_total",
)
_DECIMAL_FIELDS = (*_MONEY_FIELDS, "requested_interest_rate_annual")


class LoanApplicationCreate(DomainInputModel):
    """Validated creation payload for a LoanApplication (M03 §4.1)."""

    # Strip surrounding whitespace so "   " fails min_length instead of being stored.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_ref: str | None = Field(default=None, max_length=100)
    policy_profile_key: str = Field(min_length=1, max_length=100)
    business_name: str = Field(min_length=1, max_length=300)
    applicant_name: str = Field(min_length=1, max_length=200)
    declared_pan: str | None = Field(default=None, max_length=10)
    declared_gstin: str | None = Field(default=None, max_length=15)
    # Money: NUMERIC(18,2) in the DB — reject >2 decimals instead of letting Postgres round.
    requested_amount: Decimal = Field(gt=Decimal("0"), max_digits=18, decimal_places=2)
    requested_tenure_months: int = Field(gt=0, le=MAX_TENURE_MONTHS)
    # Ratio, NUMERIC(9,6): 0 < r < 1 (e.g. "0.165000" = 16.5% p.a.), so "16.5" is rejected.
    requested_interest_rate_annual: Decimal | None = Field(
        default=None, gt=Decimal("0"), lt=Decimal("1"), max_digits=9, decimal_places=6
    )
    declared_monthly_revenue: Decimal = Field(
        ge=Decimal("0"), max_digits=18, decimal_places=2
    )
    declared_annual_turnover: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=18, decimal_places=2
    )
    declared_existing_emi_total: Decimal = Field(
        default=Decimal("0"), ge=Decimal("0"), max_digits=18, decimal_places=2
    )
    loan_purpose: str | None = Field(default=None, max_length=500)

    @field_validator(*_DECIMAL_FIELDS, mode="before")
    @classmethod
    def _reject_float(cls, value: Any) -> Any:
        """Money/ratios must arrive as str/Decimal/int, never float (CODING_STANDARDS §5)."""
        if isinstance(value, float):
            raise ValueError("must be sent as a string (e.g. \"150000.00\"), not a float.")
        return value

    @field_validator(*_DECIMAL_FIELDS, mode="after")
    @classmethod
    def _no_negative_zero(cls, value: Decimal | None) -> Decimal | None:
        """`-0.00` is valid input but would be stored and shown as "-0.00"."""
        return abs(value) if value is not None and value == 0 else value

    @model_validator(mode="after")
    def _pan_matches_gstin(self) -> "LoanApplicationCreate":
        """GSTIN characters 3–12 embed the PAN; both given → they must agree (M03 §4.1)."""
        pan, gstin = self.declared_pan, self.declared_gstin
        if pan and gstin and gstin[2:12] != pan:
            raise ValueError(
                "declared_gstin does not match declared_pan "
                "(GSTIN characters 3-12 must equal the PAN)."
            )
        return self

    @field_validator("declared_pan")
    @classmethod
    def _validate_pan(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not PAN_REGEX.match(normalized):
            raise ValueError("declared_pan must match ^[A-Z]{5}[0-9]{4}[A-Z]$.")
        return normalized

    @field_validator("declared_gstin")
    @classmethod
    def _validate_gstin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not GSTIN_REGEX.match(normalized):
            raise ValueError("declared_gstin must be a valid 15-character GSTIN.")
        return normalized


class LoanApplicationPatch(DomainInputModel):
    """Partial update payload for PATCH /applications/{id} (DRAFT only, M03 §4.5)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_ref: str | None = Field(default=None, max_length=100)
    policy_profile_key: str | None = Field(default=None, min_length=1, max_length=100)
    business_name: str | None = Field(default=None, min_length=1, max_length=300)
    applicant_name: str | None = Field(default=None, min_length=1, max_length=200)
    declared_pan: str | None = Field(default=None, max_length=10)
    declared_gstin: str | None = Field(default=None, max_length=15)
    requested_amount: Decimal | None = Field(
        default=None, gt=Decimal("0"), max_digits=18, decimal_places=2
    )
    requested_tenure_months: int | None = Field(default=None, gt=0, le=MAX_TENURE_MONTHS)
    requested_interest_rate_annual: Decimal | None = Field(
        default=None, gt=Decimal("0"), lt=Decimal("1"), max_digits=9, decimal_places=6
    )
    declared_monthly_revenue: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=18, decimal_places=2
    )
    declared_annual_turnover: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=18, decimal_places=2
    )
    declared_existing_emi_total: Decimal | None = Field(
        default=None, ge=Decimal("0"), max_digits=18, decimal_places=2
    )
    loan_purpose: str | None = Field(default=None, max_length=500)

    @field_validator(*_DECIMAL_FIELDS, mode="before")
    @classmethod
    def _reject_float(cls, value: Any) -> Any:
        if isinstance(value, float):
            raise ValueError('must be sent as a string (e.g. "150000.00"), not a float.')
        return value

    @field_validator(*_DECIMAL_FIELDS, mode="after")
    @classmethod
    def _no_negative_zero(cls, value: Decimal | None) -> Decimal | None:
        return abs(value) if value is not None and value == 0 else value

    @field_validator("declared_pan")
    @classmethod
    def _validate_pan(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not PAN_REGEX.match(normalized):
            raise ValueError("declared_pan must match ^[A-Z]{5}[0-9]{4}[A-Z]$.")
        return normalized

    @field_validator("declared_gstin")
    @classmethod
    def _validate_gstin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().upper()
        if not GSTIN_REGEX.match(normalized):
            raise ValueError("declared_gstin must be a valid 15-character GSTIN.")
        return normalized


class SubmissionOpenRequest(DomainInputModel):
    """POST /applications/{id}/submissions (API_SPEC §2.3 step 1)."""

    carry_forward_from_submission_id: uuid.UUID | None = None


class PresignedFileRequest(DomainInputModel):
    """POST …/files/presigned-url (API_SPEC §2.3 step 2). Omit the label for a combined PDF."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    original_filename: str = Field(min_length=1, max_length=300)
    content_type: str = Field(min_length=1, max_length=50)
    declared_doc_type: DocumentType | None = None

    @field_validator("declared_doc_type")
    @classmethod
    def _not_unknown(cls, value: DocumentType | None) -> DocumentType | None:
        if value == DocumentType.UNKNOWN:
            raise ValueError("declared_doc_type cannot be UNKNOWN; omit it instead.")
        return value


class SubmissionFileView(DomainModel):
    id: uuid.UUID
    file_index: int
    original_filename: str | None = None
    content_type: str
    declared_doc_type: DocumentType | None = None
    status: SubmissionFileStatus
    file_size_bytes: int | None = None
    file_checksum: str | None = None
    page_count: int | None = None
    first_page_number: int | None = None
    failure_code: str | None = None
    carried_from_file_id: uuid.UUID | None = None
    created_at: datetime


class SubmissionView(DomainModel):
    """API read model for one submission version with its files."""

    id: uuid.UUID
    application_id: uuid.UUID
    version_no: int
    status: SubmissionStatus
    carried_forward_from: uuid.UUID | None = None
    file_count: int
    page_count: int | None = None
    set_checksum: str | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    uploaded_by: uuid.UUID
    created_at: datetime
    received_at: datetime | None = None
    processed_at: datetime | None = None
    superseded_at: datetime | None = None
    files: list[SubmissionFileView] = Field(default_factory=list)


class SubmissionSummary(DomainModel):
    id: uuid.UUID
    version_no: int
    status: SubmissionStatus
    page_count: int | None = None


class AnalysisRunSummary(DomainModel):
    id: uuid.UUID
    status: AnalysisRunStatus
    risk_tier: int | None = None


class DecisionSummary(DomainModel):
    decision: DecisionType
    reviewer_id: uuid.UUID
    decided_at: datetime
    comments: str | None = None


class ApplicationView(DomainModel):
    """API read model for a LoanApplication (M03 §4.4, API_SPEC §2.2)."""

    id: uuid.UUID
    external_ref: str | None = None
    policy_profile_key: str
    status: ApplicationStatus
    business_name: str
    applicant_name: str
    declared_pan: str | None = None
    declared_gstin: str | None = None
    requested_amount: str
    requested_tenure_months: int
    requested_interest_rate_annual: str | None = None
    declared_monthly_revenue: str
    declared_annual_turnover: str | None = None
    declared_existing_emi_total: str
    loan_purpose: str | None = None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    submitted_at: datetime | None = None
    decided_at: datetime | None = None
    latest_submission: SubmissionSummary | None = None
    current_analysis_run: AnalysisRunSummary | None = None
    decision: DecisionSummary | None = None


class LoanApplicationDomain(DomainModel):
    id: uuid.UUID
    external_ref: str | None = None
    policy_profile_key: str
    status: ApplicationStatus
    business_name: str
    applicant_name: str
    declared_pan: str | None = None
    declared_gstin: str | None = None
    requested_amount: Decimal
    requested_tenure_months: int
    requested_interest_rate_annual: Decimal | None = None
    declared_monthly_revenue: Decimal
    declared_annual_turnover: Decimal | None = None
    declared_existing_emi_total: Decimal
    loan_purpose: str | None = None
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    submitted_at: datetime | None = None
    decided_at: datetime | None = None


class SubmissionFileDomain(DomainModel):
    id: uuid.UUID
    submission_id: uuid.UUID
    file_index: int
    storage_key: str
    original_filename: str | None = None
    content_type: str
    declared_doc_type: DocumentType | None = None
    status: SubmissionFileStatus
    file_size_bytes: int | None = None
    file_checksum: str | None = None
    page_count: int | None = None
    first_page_number: int | None = None
    failure_code: str | None = None
    carried_from_file_id: uuid.UUID | None = None
    created_at: datetime


class SubmissionDomain(DomainModel):
    id: uuid.UUID
    application_id: uuid.UUID
    version_no: int
    status: SubmissionStatus
    carried_forward_from: uuid.UUID | None = None
    file_count: int
    page_count: int | None = None
    set_checksum: str | None = None
    failure_code: str | None = None
    failure_message: str | None = None
    uploaded_by: uuid.UUID
    created_at: datetime
    received_at: datetime | None = None
    processed_at: datetime | None = None
    superseded_at: datetime | None = None


class SubmissionPageDomain(DomainModel):
    id: uuid.UUID
    submission_id: uuid.UUID
    page_number: int
    file_id: uuid.UUID
    page_in_file: int
    page_text: str
    char_count: int
    has_text_layer: bool
    text_method: TextMethod
    vision_confidence: Decimal | None = None
    vision_prompt_version: str | None = None
    detected_type: DocumentType
    confidence: Decimal
    method: ClassificationMethod
    signals: dict[str, Any]
    document_id: uuid.UUID | None = None


class DocumentDomain(DomainModel):
    id: uuid.UUID
    submission_id: uuid.UUID
    file_id: uuid.UUID
    doc_type: DocumentType
    declared_doc_type: DocumentType | None = None
    type_verified: bool | None = None
    page_start: int
    page_end: int
    text_method: TextMethod
    confidence: Decimal
    extraction_status: ExtractionStatus
    extraction_summary: dict[str, Any]
    extractor_version: str | None = None
    created_at: datetime


class BankTransactionDomain(DomainModel):
    id: uuid.UUID
    document_id: uuid.UUID
    submission_id: uuid.UUID
    row_index: int
    page_number: int
    txn_date: date
    value_date: date | None = None
    narration: str
    reference: str | None = None
    direction: TxnDirection
    amount: Decimal
    balance: Decimal | None = None
    balance_check_ok: bool | None = None
    counterparty_key: str | None = None
    rule_tags: list[str]


class TransactionClassificationDomain(DomainModel):
    id: uuid.UUID
    analysis_run_id: uuid.UUID
    transaction_id: uuid.UUID
    category: TxnCategory
    confidence: Decimal
    method: ClassificationMethod
    prompt_version: str | None = None


class AnalysisRunDomain(DomainModel):
    id: uuid.UUID
    application_id: uuid.UUID
    submission_id: uuid.UUID
    thread_id: str
    status: AnalysisRunStatus
    policy_profile_id: uuid.UUID
    prompt_versions: dict[str, str]
    llm_provider: str | None = None
    llm_model: str | None = None
    risk_tier: int | None = None
    tier_reasons: list[dict[str, Any]] | None = None
    failure_message: str | None = None
    started_at: datetime
    awaiting_decision_at: datetime | None = None
    completed_at: datetime | None = None


class AnalysisMetricDomain(DomainModel):
    id: uuid.UUID
    analysis_run_id: uuid.UUID
    metric_key: str
    period: str | None = None
    value: Decimal | None = None
    unit: MetricUnit
    details: dict[str, Any]


class FindingDomain(DomainModel):
    id: uuid.UUID
    analysis_run_id: uuid.UUID
    code: str
    category: FindingCategory
    severity: Severity
    source: FindingSource
    title: str
    description: str
    citations: list[dict[str, Any]]
    values: dict[str, str]
    policy_rule_id: str | None = None
    confidence: Decimal | None = None
    created_at: datetime


class DecisionDomain(DomainModel):
    id: uuid.UUID
    application_id: uuid.UUID
    analysis_run_id: uuid.UUID
    decision: DecisionType
    comments: str | None = None
    reviewer_id: uuid.UUID
    decided_at: datetime
    resulting_status: ApplicationStatus


class CreditMemoDomain(DomainModel):
    id: uuid.UUID
    application_id: uuid.UUID
    analysis_run_id: uuid.UUID
    decision_id: uuid.UUID | None = None
    version: int
    content_markdown: str
    content_hash: str
    prompt_version: str | None = None
    generated_at: datetime
