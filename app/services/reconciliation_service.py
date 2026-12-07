"""
app/services/reconciliation_service.py
--------------------------------------
Builds the reconciliation input (M09) from the database for one analysis run, runs the pure
engine and stores the rule findings. Called by the workflow (P1-11) after the metrics.
"""

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domain.enums import DocumentType, FindingSource, TextMethod
from app.engine.inputs import Metric
from app.engine.policy import PolicyProfileSpec
from app.engine.reconciliation import (
    ApplicantFacts,
    DocumentInfo,
    ObservedIdentity,
    ReconciliationInput,
    RuleFinding,
    reconcile,
)
from app.extractors.common import GSTIN_RE, PAN_RE
from app.repositories.analysis_repo import Finding
from app.repositories.applications_repo import get_application_by_id
from app.repositories.documents_repo import (
    list_documents_for_submission,
    list_pages_for_submission,
)
from app.repositories.submissions_repo import list_files_for_submission
from app.services.metrics_service import build_metrics_input

logger = logging.getLogger(__name__)

FINDING_ID_NAMESPACE = uuid.UUID("c41f8e27-93ab-4d6e-8f15-6b2a0d7e3c91")
# Identity values are only harvested from identity documents. Bank statements and other pages
# can show counterparties' identifiers, which would raise false CRITICAL mismatches; the
# application form is the declaration itself (D-051).
IDENTITY_SOURCES = frozenset({DocumentType.KYC, DocumentType.ITR, DocumentType.GST_RETURN})
_NOT_PRESENT = frozenset({DocumentType.UNKNOWN, DocumentType.OTHER})


async def build_reconciliation_input(
    db: AsyncSession,
    *,
    analysis_run_id: uuid.UUID,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    spec: PolicyProfileSpec,
    metrics: list[Metric],
) -> ReconciliationInput:
    app_row = await get_application_by_id(db, application_id)
    if app_row is None:
        raise ValueError(f"Application {application_id} not found")
    metrics_input, _ = await build_metrics_input(
        db,
        analysis_run_id=analysis_run_id,
        application_id=application_id,
        submission_id=submission_id,
        spec=spec,
    )
    documents = [
        DocumentInfo(
            document_id=d.id,
            file_id=d.file_id,
            doc_type=DocumentType(d.doc_type),
            page_start=d.page_start,
            page_end=d.page_end,
            extraction_status=d.extraction_status,
            declared_doc_type=DocumentType(d.declared_doc_type) if d.declared_doc_type else None,
            type_verified=d.type_verified,
            summary=d.extraction_summary or {},
        )
        for d in await list_documents_for_submission(db, submission_id)
    ]
    pages = await list_pages_for_submission(db, submission_id)
    files = await list_files_for_submission(db, submission_id)
    doc_type_of = {d.document_id: d.doc_type for d in documents}

    present = {d.doc_type for d in documents} - _NOT_PRESENT
    missing = [r.type for r in spec.required_documents if r.type not in present]
    unknown = [
        p.page_number
        for p in pages
        if p.document_id is not None and doc_type_of.get(p.document_id) == DocumentType.UNKNOWN
    ]
    image_only = [
        p.page_number
        for p in pages
        if not p.has_text_layer and (p.signals or {}).get("reason") != "duplicate_file"
    ]
    vision_pages = [p.page_number for p in pages if p.text_method == str(TextMethod.LLM_VISION)]
    low_legibility = [
        p.page_number
        for p in pages
        if p.text_method == str(TextMethod.LLM_VISION)
        and (
            bool((p.signals or {}).get("low_legibility"))
            or int((p.signals or {}).get("illegible_count") or 0) > 0
            or (
                p.vision_confidence is not None
                and p.vision_confidence < settings.VISION_MIN_CONFIDENCE
            )
        )
    ]
    duplicates = sorted(
        {p.file_id for p in pages if (p.signals or {}).get("reason") == "duplicate_file"},
        key=str,
    )
    identities: list[ObservedIdentity] = []
    for p in pages:
        if p.document_id is None or doc_type_of.get(p.document_id) not in IDENTITY_SOURCES:
            continue
        for value in sorted(set(GSTIN_RE.findall(p.page_text))):
            identities.append(ObservedIdentity("GSTIN", value, p.document_id, p.page_number))
        gstin_pans = {g[2:12] for g in GSTIN_RE.findall(p.page_text)}
        for value in sorted(set(PAN_RE.findall(p.page_text)) - gstin_pans):
            identities.append(ObservedIdentity("PAN", value, p.document_id, p.page_number))

    return ReconciliationInput(
        applicant=ApplicantFacts(
            business_name=app_row.business_name,
            applicant_name=app_row.applicant_name,
            declared_monthly_revenue=app_row.declared_monthly_revenue,
            declared_existing_emi_total=app_row.declared_existing_emi_total or Decimal("0"),
            declared_pan=app_row.declared_pan,
            declared_gstin=app_row.declared_gstin,
        ),
        metrics={m.key: m for m in metrics if m.period is None},
        transactions=metrics_input.transactions,
        documents=documents,
        total_pages=len(pages),
        missing_required_documents=missing,
        unknown_page_numbers=unknown,
        image_only_page_numbers=image_only,
        vision_page_numbers=vision_pages,
        low_legibility_vision_pages=low_legibility,
        duplicate_file_ids=duplicates,
        invalid_files=[(f.id, f.failure_code or "UNKNOWN") for f in files if f.status == "INVALID"],
        identities=identities,
    )


async def persist_rule_findings(
    db: AsyncSession, analysis_run_id: uuid.UUID, findings: list[RuleFinding]
) -> None:
    """Replace this run's RULE findings (SYSTEM/AI findings from other nodes are kept).
    Not committed."""
    await db.execute(
        delete(Finding).where(
            Finding.analysis_run_id == analysis_run_id,
            Finding.source == str(FindingSource.RULE),
        )
    )
    now = datetime.now(UTC)
    db.add_all(
        Finding(
            id=uuid.uuid5(FINDING_ID_NAMESPACE, f"{analysis_run_id}:{i}:{f.code}"),
            analysis_run_id=analysis_run_id,
            code=f.code,
            category=str(f.category),
            severity=str(f.severity),
            source=str(f.source),
            title=f.title[:200],
            description=f.description,
            citations=[c.as_dict() for c in f.citations],
            values=f.values,
            created_at=now,
        )
        for i, f in enumerate(findings)
    )
    await db.flush()


async def reconcile_and_store(
    db: AsyncSession,
    *,
    analysis_run_id: uuid.UUID,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    spec: PolicyProfileSpec,
    metrics: list[Metric],
) -> list[RuleFinding]:
    inp = await build_reconciliation_input(
        db,
        analysis_run_id=analysis_run_id,
        application_id=application_id,
        submission_id=submission_id,
        spec=spec,
        metrics=metrics,
    )
    findings = reconcile(inp, spec)
    await persist_rule_findings(db, analysis_run_id, findings)
    logger.info(
        "Stored %d rule finding(s) for run %s",
        len(findings),
        analysis_run_id,
        extra={"analysis_run_id": str(analysis_run_id)},
    )
    return findings


async def list_findings(db: AsyncSession, analysis_run_id: uuid.UUID) -> list[Finding]:
    rows = await db.execute(select(Finding).where(Finding.analysis_run_id == analysis_run_id))
    return list(rows.scalars().all())
