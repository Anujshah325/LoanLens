"""
eval/run.py
-----------
LoanLens M15 Evaluation Harness CLI and runner (P1-13).

Runs the full LoanLens pipeline over a synthetic M16 dataset in either:
  1. Isolated PostgreSQL evaluation DB mode (`EVAL_DATABASE_URL`), testing full persistence,
     LangGraph execution, audit ledger chaining (`SC-10`), and tamper detection; or
  2. In-memory real-engine mode (used by fast offline runs and pytest in `--llm stub` mode).

Usage:
    uv run python -m eval.run --dataset synth/output/dev_v1 --llm stub --limit 5
"""

import argparse
import asyncio
import copy
import json
import logging
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.domain.enums import (
    ApplicationStatus,
    DocumentType,
    ReviewerRole,
    TextMethod,
    TxnCategory,
    TxnDirection,
)
from app.domain.models import LoanApplicationCreate
from app.engine.inputs import (
    ClassifiedTxn,
    DeclaredFigures,
    MetricsInput,
    StatementSummary,
)
from app.engine.metrics import compute_metrics
from app.engine.policy import evaluate_tier
from app.engine.reconciliation import (
    ApplicantFacts,
    DocumentInfo,
    ObservedIdentity,
    ReconciliationInput,
    reconcile,
)
from app.extractors.common import GSTIN_RE, PAN_RE
from app.repositories.analysis_repo import AnalysisMetric, AnalysisRun, Finding
from app.repositories.applications_repo import LoanApplication
from app.repositories.audit_repo import AuditEvent
from app.repositories.decisions_repo import CreditMemo
from app.repositories.documents_repo import Document, SubmissionPage
from app.repositories.policies_repo import PolicyProfile
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission
from app.repositories.transactions_repo import BankTransaction, TransactionClassification
from app.services import ingestion_service, submission_service
from app.services.analysis_graph import GraphDeps, build_graph
from app.services.analysis_service import prompt_versions, start_analysis_run
from app.services.application_service import create_application
from app.services.audit_service import compute_payload_hash, verify_events_chain
from app.services.classifier import classify
from app.services.document_pipeline import (
    TXN_ID_NAMESPACE,
    SplitterPipeline,
    _ProfileInputs,
    run_extractors,
)
from app.services.ingestion_service import sha256_file
from app.services.llm import get_llm, get_vision_llm, llm_identity
from app.services.llm_usage import begin_llm_recording, end_llm_recording
from app.services.memo import MemoContext, hash_memo_markdown, render_credit_memo_markdown
from app.services.metrics_service import USABLE_EXTRACTION, params_from_profile, quantise
from app.services.policy_service import load_profiles_from_dir, sync_profiles
from app.services.reconciliation_service import IDENTITY_SOURCES
from app.services.reviewer_service import generate_api_key
from app.services.submission_service import open_submission
from app.splitter import LocalSubmissionFile, read_pages, split_and_verify
from app.splitter.grouping import document_id_for
from app.splitter.vision import InMemoryTranscriptionCache
from app.tasks.workflow import execute_analysis
from eval.cost import DEFAULT_PRICING_PATH, Pricing, load_pricing, summarize_case_usage
from eval.dataset_integrity import verify_dataset
from eval.metrics import (
    CaseEvalResult,
    CaseEvaluationInput,
    aggregate_evaluation,
    evaluate_case,
    make_synthetic_uuid,
)
from eval.report import write_eval_reports

logger = logging.getLogger(__name__)

PROFILES_DIR = Path("policies/profiles")


@dataclass(frozen=True)
class _EvalTxnAdapter:
    id: uuid.UUID
    document_id: uuid.UUID
    direction: str
    amount: Decimal
    narration: str
    counterparty_key: str | None
    rule_tags: list[str]
    txn_date: date


class InMemoryObjectStorage:
    """In-memory stand-in for S3/MinIO during evaluation runs so no external bucket is mutated."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def generate_presigned_post(self, Bucket: str, Key: str, Fields, Conditions, ExpiresIn):  # noqa: N803
        return {"url": f"http://eval-s3/{Bucket}", "fields": {"key": Key, **Fields}}

    def head_object(self, Bucket: str, Key: str):  # noqa: N803
        from botocore.exceptions import ClientError

        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def upload_fileobj(self, fileobj, Bucket: str, Key: str, ExtraArgs=None):  # noqa: N803
        self.objects[Key] = fileobj.read()

    def download_file(self, Bucket: str, Key: str, Filename: str):  # noqa: N803
        from botocore.exceptions import ClientError

        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "GetObject")
        Path(Filename).write_bytes(self.objects[Key])


def _git_commit_short() -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
        return res.stdout.strip() or None
    except Exception:
        return None


def _date_or_none(value: Any) -> date | None:
    return date.fromisoformat(value) if value else None


def _dec_or_none(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def _allowed_memo_inr(
    declared_rev: Decimal,
    declared_emi: Decimal,
    declared_turnover: Decimal | None,
    metrics: dict[str, Decimal | None],
    *,
    requested_amount: Decimal | None = None,
    findings: list[Any] | None = None,
) -> list[Decimal]:
    import re

    allowed: list[Decimal] = [declared_rev, declared_emi]
    if declared_turnover is not None:
        allowed.append(declared_turnover)
    if requested_amount is not None:
        allowed.append(requested_amount)
    for val in metrics.values():
        if val is not None:
            allowed.append(val)
    ver_rev = metrics.get("verified_monthly_revenue")
    if ver_rev is not None:
        allowed.append(ver_rev - declared_rev)
    det_emi = metrics.get("detected_emi_total")
    if det_emi is not None:
        allowed.append(det_emi - declared_emi)
    ver_turn = metrics.get("itr_latest_turnover") or metrics.get("gst_turnover_window_total")
    if declared_turnover is not None and ver_turn is not None:
        allowed.append(ver_turn - declared_turnover)
    for finding in findings or ():
        desc = (
            finding.get("description", "")
            if isinstance(finding, dict)
            else getattr(finding, "description", "")
        )
        for token in re.findall(r"-?₹([0-9,]+\.[0-9]{2})", str(desc)):
            sign = -1 if desc[max(0, desc.find(token) - 2) : desc.find(token)] == "-₹" else 1
            allowed.append(Decimal(token.replace(",", "")) * sign)
        vals = (
            finding.get("values") or {}
            if isinstance(finding, dict)
            else getattr(finding, "values", None) or {}
        )
        for raw_val in vals.values():
            try:
                allowed.append(Decimal(str(raw_val)))
            except Exception:
                continue
    return allowed


def _load_cases(dataset_dir: Path, limit: int | None) -> list[tuple[Path, dict[str, Any]]]:
    gt_files = sorted(dataset_dir.glob("case_*.ground_truth.json"))
    if not gt_files:
        raise FileNotFoundError(f"No case_*.ground_truth.json files found in {dataset_dir}")
    if limit is not None and limit > 0:
        gt_files = gt_files[:limit]
    return [(p, json.loads(p.read_text(encoding="utf-8"))) for p in gt_files]


def _case_files_for_mode(
    gt_path: Path,
    truth: dict[str, Any],
    mode: str,
) -> tuple[list[tuple[Path, str | None]], bool | None]:
    case_id = truth["case_id"]
    if mode == "per_doc":
        files_dir = gt_path.parent / f"{case_id}_files"
        manifest = json.loads((files_dir / "files.json").read_text(encoding="utf-8"))
        file_specs = [
            (files_dir / item["filename"], item.get("declared_doc_type")) for item in manifest
        ]
        expected_mismatch = any(bool(item.get("label_mismatch")) for item in manifest)
        return file_specs, expected_mismatch

    combined_pdf = gt_path.parent / f"{case_id}.pdf"
    return [(combined_pdf, None)], None


def _infer_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    return "application/pdf"


def _count_file_pages(file_path: Path) -> int:
    if _infer_content_type(file_path) != "application/pdf":
        return 1
    import pdfplumber

    with pdfplumber.open(str(file_path)) as pdf:
        return len(pdf.pages)


def evaluate_case_in_memory(
    *,
    gt_path: Path,
    truth: dict[str, Any],
    spec: Any,
    profile_row: PolicyProfile,
    splitter_llm: Any | None,
    classifier_llm: Any | None,
    vision_llm: Any | None = None,
    vision_cache: InMemoryTranscriptionCache | None = None,
    upload_mode: str = "combined",
) -> CaseEvalResult:
    """Execute the real Phase-1 engines (M05–M13) in memory over one synthetic case."""
    started = time.perf_counter()
    case_id = str(truth["case_id"])
    declared_dict = truth["declared"]
    app_id = make_synthetic_uuid(f"app:{case_id}")
    sub_id = make_synthetic_uuid(f"sub:{case_id}:{upload_mode}")
    run_id = make_synthetic_uuid(f"run:{case_id}:{upload_mode}")
    now = datetime.now(UTC)

    file_specs, expected_mismatch = _case_files_for_mode(gt_path, truth, upload_mode)
    local_files: list[LocalSubmissionFile] = []
    next_page = 1
    for idx, (path, declared_doc_type) in enumerate(file_specs):
        p_count = _count_file_pages(path)
        local_files.append(
            LocalSubmissionFile(
                file_id=make_synthetic_uuid(f"file:{case_id}:{idx}"),
                file_index=idx,
                path=path,
                content_type=_infer_content_type(path),
                declared_doc_type=declared_doc_type,
                file_checksum=sha256_file(path),
                first_page_number=next_page,
                page_count=p_count,
            )
        )
        next_page += p_count

    page_texts = read_pages(local_files, vision=vision_llm, cache=vision_cache)
    req_types = [r.type for r in spec.required_documents]
    split_result = split_and_verify(
        local_files, page_texts, required_documents=req_types, llm=splitter_llm
    )
    extractions = run_extractors(
        split_result,
        local_files,
        page_texts,
        _ProfileInputs(
            req_types,
            spec.extraction.balance_ok_min,
            spec.extraction.balance_ok_partial_min,
        ),
        llm=splitter_llm,
    )

    doc_type_by_id: dict[uuid.UUID, DocumentType] = {}
    held_out_by_doc_id: dict[uuid.UUID, bool] = {}
    doc_infos: list[DocumentInfo] = []
    statements: list[StatementSummary] = []
    extracted_txns: list[_EvalTxnAdapter] = []
    extracted_txn_meta: list[dict[str, Any]] = []
    txn_pages_by_id: dict[str, int] = {}
    own_names: set[str] = {str(declared_dict["business_name"])}

    gt_bank_held_out = bool(truth.get("held_out_layout"))
    for d in split_result.documents:
        doc_id = document_id_for(d.key)
        doc_type_by_id[doc_id] = d.doc_type
        held_out_by_doc_id[doc_id] = gt_bank_held_out and d.doc_type == DocumentType.BANK_STATEMENT
        ext = extractions.get(d.key)
        status = str(ext.status) if ext else "SKIPPED"
        summary = {**(ext.summary if ext else {}), "mismatch": d.mismatch}
        doc_infos.append(
            DocumentInfo(
                document_id=doc_id,
                file_id=d.file_id,
                doc_type=d.doc_type,
                page_start=d.page_start,
                page_end=d.page_end,
                extraction_status=status,
                declared_doc_type=d.declared_doc_type,
                type_verified=d.type_verified,
                summary=summary,
            )
        )
        holder = summary.get("account_holder")
        if holder:
            own_names.add(str(holder))
        if d.doc_type == DocumentType.BANK_STATEMENT and status in USABLE_EXTRACTION:
            statements.append(
                StatementSummary(
                    document_id=doc_id,
                    account=summary.get("account_number_masked"),
                    period_start=_date_or_none(summary.get("period_start")),
                    period_end=_date_or_none(summary.get("period_end")),
                    opening_balance=_dec_or_none(summary.get("opening_balance")),
                    closing_balance=_dec_or_none(summary.get("closing_balance")),
                    rows_balance_ok=int(summary.get("rows_balance_ok") or 0),
                    rows_balance_failed=int(summary.get("rows_balance_failed") or 0),
                )
            )
        for row in ext.rows if ext else []:
            txn_id = uuid.uuid5(TXN_ID_NAMESPACE, f"{doc_id}:{row.row_index}")
            txn_pages_by_id[str(txn_id)] = row.page_number
            extracted_txns.append(
                _EvalTxnAdapter(
                    id=txn_id,
                    document_id=doc_id,
                    direction=str(row.direction),
                    amount=row.amount,
                    narration=row.narration,
                    counterparty_key=row.counterparty_key,
                    rule_tags=list(row.rule_tags),
                    txn_date=row.txn_date,
                )
            )
            extracted_txn_meta.append(
                {
                    "id": str(txn_id),
                    "document_id": str(doc_id),
                    "row_index": row.row_index,
                    "page_number": row.page_number,
                    "txn_date": row.txn_date.isoformat(),
                    "direction": str(row.direction),
                    "amount": str(row.amount),
                    "balance": str(row.balance) if row.balance is not None else None,
                    "balance_check_ok": row.balance_check_ok,
                    "counterparty_key": row.counterparty_key,
                    "rule_tags": tuple(row.rule_tags),
                    "held_out": held_out_by_doc_id[doc_id],
                }
            )

    verdicts, _stats = classify(
        extracted_txns,
        llm=classifier_llm,
        context={
            "business_name": declared_dict["business_name"],
            "applicant_name": declared_dict["applicant_name"],
        },
        own_names=sorted(n for n in own_names if n),
    )

    usable_doc_ids = {s.document_id for s in statements}
    classified_txns: list[ClassifiedTxn] = []
    pred_txns_eval: list[dict[str, Any]] = []
    for t in extracted_txn_meta:
        tid = uuid.UUID(t["id"])
        cat = verdicts[tid].category
        pred_txns_eval.append({**t, "category": str(cat)})
        doc_id = uuid.UUID(t["document_id"])
        if doc_id in usable_doc_ids:
            classified_txns.append(
                ClassifiedTxn(
                    id=tid,
                    document_id=doc_id,
                    row_index=t["row_index"],
                    page_number=t["page_number"],
                    txn_date=date.fromisoformat(t["txn_date"]),
                    direction=TxnDirection(t["direction"]),
                    amount=Decimal(t["amount"]),
                    balance=Decimal(t["balance"]) if t["balance"] is not None else None,
                    category=cat,
                    counterparty_key=t["counterparty_key"],
                    rule_tags=t["rule_tags"],
                )
            )

    declared_fig = DeclaredFigures(
        requested_amount=Decimal(declared_dict["requested_amount"]),
        requested_tenure_months=int(declared_dict["requested_tenure_months"]),
        requested_interest_rate_annual=Decimal(declared_dict["requested_interest_rate_annual"]),
        declared_monthly_revenue=Decimal(declared_dict["declared_monthly_revenue"]),
        declared_existing_emi_total=Decimal(declared_dict["declared_existing_emi_total"]),
    )
    computed_metrics = compute_metrics(
        MetricsInput(declared_fig, classified_txns, statements, params_from_profile(spec))
    )
    agg_metrics = {m.key: m for m in computed_metrics if m.period is None}

    texts_by_page = {p.page_number: p for p in page_texts}
    manifest = split_result.manifest
    missing_docs = list(manifest.missing_required_documents)
    unknown_pages = list(manifest.unknown_page_numbers)
    image_only_pages = list(manifest.image_only_page_numbers)
    vision_pages = [p.page_number for p in page_texts if p.text_method == TextMethod.LLM_VISION]
    low_legibility_pages = [
        p.page_number
        for p in page_texts
        if p.text_method == TextMethod.LLM_VISION
        and (
            bool(p.vision_signals.get("low_legibility"))
            or int(p.vision_signals.get("illegible_count") or 0) > 0
            or (
                p.vision_confidence is not None
                and p.vision_confidence < settings.VISION_MIN_CONFIDENCE
            )
        )
    ]
    duplicate_file_ids = [d.file_id for d in manifest.duplicate_files]
    identities: list[ObservedIdentity] = []
    for cp in split_result.pages:
        if cp.document_key is None:
            continue
        doc_id = document_id_for(cp.document_key)
        if doc_type_by_id.get(doc_id) not in IDENTITY_SOURCES:
            continue
        txt = texts_by_page[cp.page_number].text
        for val in sorted(set(GSTIN_RE.findall(txt))):
            identities.append(ObservedIdentity("GSTIN", val, doc_id, cp.page_number))
        gstin_pans = {g[2:12] for g in GSTIN_RE.findall(txt)}
        for val in sorted(set(PAN_RE.findall(txt)) - gstin_pans):
            identities.append(ObservedIdentity("PAN", val, doc_id, cp.page_number))

    rule_findings = reconcile(
        ReconciliationInput(
            applicant=ApplicantFacts(
                business_name=declared_dict["business_name"],
                applicant_name=declared_dict["applicant_name"],
                declared_monthly_revenue=declared_fig.declared_monthly_revenue,
                declared_existing_emi_total=declared_fig.declared_existing_emi_total,
                declared_pan=declared_dict.get("declared_pan"),
                declared_gstin=declared_dict.get("declared_gstin"),
            ),
            metrics=agg_metrics,
            transactions=classified_txns,
            documents=doc_infos,
            total_pages=len(page_texts),
            missing_required_documents=missing_docs,
            unknown_page_numbers=unknown_pages,
            image_only_page_numbers=image_only_pages,
            vision_page_numbers=vision_pages,
            low_legibility_vision_pages=low_legibility_pages,
            duplicate_file_ids=duplicate_file_ids,
            invalid_files=[],
            identities=identities,
        ),
        spec,
    )

    orm_findings = [
        Finding(
            id=make_synthetic_uuid(f"fnd:{case_id}:{idx}"),
            analysis_run_id=run_id,
            code=rf.code,
            category=str(rf.category),
            severity=str(rf.severity),
            source=str(rf.source),
            title=rf.title,
            description=rf.description,
            citations=[c.as_dict() for c in rf.citations],
            values={k: str(v) for k, v in rf.values.items()},
            created_at=now,
        )
        for idx, rf in enumerate(rule_findings)
    ]
    tier_result = evaluate_tier(orm_findings, {k: m.value for k, m in agg_metrics.items()}, spec)

    orm_metrics = [
        AnalysisMetric(
            id=make_synthetic_uuid(f"met:{case_id}:{m.key}:{m.period}"),
            analysis_run_id=run_id,
            metric_key=m.key,
            period=m.period,
            value=quantise(m),
            unit=str(m.unit),
            details=m.details,
        )
        for m in computed_metrics
    ]
    app_row = LoanApplication(
        id=app_id,
        external_ref=declared_dict.get("external_ref"),
        policy_profile_key=declared_dict["policy_profile_key"],
        status=str(ApplicationStatus.IN_REVIEW),
        business_name=declared_dict["business_name"],
        applicant_name=declared_dict["applicant_name"],
        declared_pan=declared_dict.get("declared_pan"),
        declared_gstin=declared_dict.get("declared_gstin"),
        requested_amount=declared_fig.requested_amount,
        requested_tenure_months=declared_fig.requested_tenure_months,
        requested_interest_rate_annual=declared_fig.requested_interest_rate_annual,
        declared_monthly_revenue=declared_fig.declared_monthly_revenue,
        declared_annual_turnover=_dec_or_none(declared_dict.get("declared_annual_turnover")),
        declared_existing_emi_total=declared_fig.declared_existing_emi_total,
        loan_purpose=declared_dict["loan_purpose"],
        created_by=make_synthetic_uuid("eval-intake"),
        created_at=now,
        updated_at=now,
        submitted_at=now,
    )
    run_row = AnalysisRun(
        id=run_id,
        application_id=app_id,
        submission_id=sub_id,
        thread_id=str(run_id),
        status="AWAITING_DECISION",
        policy_profile_id=profile_row.id,
        prompt_versions=prompt_versions(),
        llm_provider="stub" if classifier_llm is None else settings.LLM_PROVIDER,
        llm_model=None if classifier_llm is None else settings.llm_identity()[1],
        risk_tier=tier_result.tier,
        tier_reasons=[r.model_dump(mode="json") for r in tier_result.reasons],
        started_at=now,
        awaiting_decision_at=now,
    )
    sub_row = Submission(
        id=sub_id,
        application_id=app_id,
        version_no=1,
        status="PROCESSED",
        set_checksum="e" * 64,
        file_count=len(local_files),
        page_count=len(page_texts),
        uploaded_by=make_synthetic_uuid("eval-intake"),
        created_at=now,
    )
    manifest_entries = [
        {
            "doc_type": str(d.doc_type),
            "source_filename": next(
                (f.path.name for f in local_files if f.file_id == d.file_id), "—"
            ),
            "page_start": d.page_start,
            "page_end": d.page_end,
            "text_method": (
                "LLM_VISION"
                if any(
                    texts_by_page[pn].text_method == TextMethod.LLM_VISION
                    for pn in range(d.page_start, d.page_end + 1)
                    if pn in texts_by_page
                )
                else "PDF_TEXT"
            ),
            "extraction_status": d.extraction_status,
        }
        for d in doc_infos
    ]
    memo_md = render_credit_memo_markdown(
        MemoContext(
            application=app_row,
            analysis_run=run_row,
            policy_profile=profile_row,
            submission=sub_row,
            metrics=orm_metrics,
            findings=orm_findings,
            manifest_entries=manifest_entries,
            missing_required_documents=[str(d) for d in missing_docs],
            unknown_page_numbers=unknown_pages,
            image_only_page_numbers=image_only_pages,
            generated_at=now,
        )
    )
    memo_hash = hash_memo_markdown(memo_md)
    pred_metric_map = {m.metric_key: m.value for m in orm_metrics if m.period is None}
    pred_findings = [
        {
            "code": f.code,
            "severity": f.severity,
            "source": f.source,
            "citations": f.citations,
            "values": f.values,
        }
        for f in orm_findings
    ]
    label_detected = (
        any(f["code"] == "FND_DOC_TYPE_MISMATCH" for f in pred_findings)
        if upload_mode == "per_doc"
        else None
    )
    elapsed = Decimal(str(round(time.perf_counter() - started, 4)))

    return evaluate_case(
        CaseEvaluationInput(
            case_id=case_id,
            personas=list(truth.get("personas", [])),
            layout=str(truth.get("layout", "UNKNOWN")),
            held_out_layout=gt_bank_held_out,
            duration_seconds=elapsed,
            reached_human_gate=tier_result.tier in {1, 2, 3, 4},
            gt_pages=list(truth.get("pages", [])),
            pred_pages=[
                {
                    "page_number": cp.page_number,
                    "detected_type": str(cp.detected_type),
                    "has_text_layer": texts_by_page[cp.page_number].has_text_layer,
                    "text_method": str(texts_by_page[cp.page_number].text_method),
                }
                for cp in split_result.pages
            ],
            gt_transactions=list(truth.get("transactions", [])),
            pred_transactions=pred_txns_eval,
            gt_expected_metrics=dict(truth.get("expected_metrics", {})),
            pred_metrics=pred_metric_map,
            gt_planted_anomalies=list(truth.get("planted_anomalies", [])),
            gt_expected_incidental=list(truth.get("expected_incidental", [])),
            pred_findings=pred_findings,
            valid_page_numbers={p.page_number for p in page_texts},
            valid_document_ids={str(d.document_id) for d in doc_infos},
            txn_pages_by_id=txn_pages_by_id,
            memo_markdown=memo_md,
            memo_hash=memo_hash,
            allowed_inr_values=_allowed_memo_inr(
                declared_fig.declared_monthly_revenue,
                declared_fig.declared_existing_emi_total,
                app_row.declared_annual_turnover,
                pred_metric_map,
                requested_amount=declared_fig.requested_amount,
                findings=orm_findings,
            ),
            label_mismatch_expected=expected_mismatch,
            label_mismatch_detected=label_detected,
        )
    )


def _assert_safe_eval_db(eval_db_url: str, schema: str | None) -> str:
    """Refuse to run destructive eval setup against non-eval dev/prod DB/public schema (R-19)."""
    db_name = eval_db_url.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if schema and schema != "public":
        return schema
    if "eval" in db_name or "test" in db_name:
        return "public"
    raise RuntimeError(
        f"Refusing to run eval directly against '{db_name}' public schema. "
        "Provide an EVAL_DATABASE_URL whose database name includes 'eval'/'test' "
        "or pass --schema loanlens_eval."
    )


def _rejected_case_result(
    truth: dict[str, Any], *, duration: Decimal, reason: str
) -> CaseEvalResult:
    """Score a case whose pack the pipeline refused: nothing predicted, every truth item missed."""
    result = evaluate_case(
        CaseEvaluationInput(
            case_id=str(truth["case_id"]),
            personas=list(truth.get("personas", [])),
            layout=str(truth.get("layout", "UNKNOWN")),
            held_out_layout=bool(truth.get("held_out_layout")),
            duration_seconds=duration,
            reached_human_gate=False,
            gt_pages=list(truth.get("pages", [])),
            pred_pages=[],
            gt_transactions=list(truth.get("transactions", [])),
            pred_transactions=[],
            gt_expected_metrics=dict(truth.get("expected_metrics", {})),
            pred_metrics={},
            gt_planted_anomalies=list(truth.get("planted_anomalies", [])),
            gt_expected_incidental=list(truth.get("expected_incidental", [])),
            pred_findings=[],
            valid_page_numbers=set(),
            valid_document_ids=set(),
            txn_pages_by_id={},
        )
    )
    return replace(result, rejected_reason=reason)


async def _run_db_eval(
    *,
    cases: list[tuple[Path, dict[str, Any]]],
    eval_db_url: str,
    schema: str | None,
    splitter_llm: Any | None,
    classifier_llm: Any | None,
    vision_llm: Any | None = None,
    upload_mode: str,
    sleep_seconds: float,
    tmp_root: Path,
    pricing: Pricing,
) -> tuple[list[CaseEvalResult], bool, bool]:
    """Execute evaluation end-to-end against an isolated Postgres database/schema."""
    from alembic import command
    from alembic.config import Config

    from app.core import storage as storage_mod

    target_schema = _assert_safe_eval_db(eval_db_url, schema)
    sync_url = eval_db_url.replace("postgresql+psycopg://", "postgresql://")
    async_url = (
        eval_db_url
        if eval_db_url.startswith("postgresql+psycopg://")
        else eval_db_url.replace("postgresql://", "postgresql+psycopg://")
    )

    connect_args = (
        {"options": f"-c search_path={target_schema},public"} if target_schema != "public" else {}
    )
    setup_engine = create_async_engine(async_url)
    try:
        async with setup_engine.begin() as conn:
            if target_schema != "public":
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {target_schema} CASCADE"))
                await conn.execute(text(f"CREATE SCHEMA {target_schema}"))
            else:
                await conn.execute(text("DROP SCHEMA public CASCADE"))
                await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await setup_engine.dispose()

    cfg = Config("alembic.ini")
    if target_schema != "public":
        sep = "&" if "?" in sync_url else "?"
        alembic_url = f"{sync_url}{sep}options=-csearch_path%3D{target_schema},public"
    else:
        alembic_url = sync_url
    # Alembic stores options in a ConfigParser, where "%" starts an interpolation; URL-encoded
    # characters (the search_path option, or a quoted password) must be escaped as "%%".
    cfg.set_main_option("sqlalchemy.url", alembic_url.replace("%", "%%"))
    if target_schema != "public":
        cfg.attributes["version_table_schema"] = target_schema
    command.upgrade(cfg, "head")

    # Guard (R-19): the eval tables must exist in the eval schema itself. Otherwise the
    # search_path would silently resolve them to tables in `public` (e.g. a dev database).
    check_engine = create_async_engine(async_url)
    try:
        async with check_engine.connect() as conn:
            found = (
                await conn.execute(
                    text("SELECT to_regclass(:t)"), {"t": f"{target_schema}.reviewers"}
                )
            ).scalar()
    finally:
        await check_engine.dispose()
    if found is None:
        raise RuntimeError(
            f"Migrations did not create tables in schema '{target_schema}'; refusing to run."
        )

    engine = create_async_engine(async_url, connect_args=connect_args)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    fake_s3 = InMemoryObjectStorage()
    orig_s3 = storage_mod.s3_client
    storage_mod.s3_client = fake_s3

    try:
        async with session_factory() as db:
            loaded_profiles = load_profiles_from_dir(PROFILES_DIR)
            await sync_profiles(db, loaded_profiles)
            intake = Reviewer(
                id=uuid.uuid4(),
                display_name="eval-intake",
                email="eval-intake@loanlens.test",
                role=str(ReviewerRole.INTAKE),
                api_key_prefix=generate_api_key()[1],
                api_key_hash="0" * 64,
                is_active=True,
                created_at=datetime.now(UTC),
            )
            db.add(intake)
            await db.commit()

        graph = build_graph(
            GraphDeps(
                session_factory=session_factory,
                llm_factory=lambda purpose: (
                    splitter_llm if purpose == "splitter" else classifier_llm
                ),
            ),
            checkpointer=MemorySaver(),
        )
        orig_enqueue_analysis = ingestion_service.enqueue_analysis
        ingestion_service.enqueue_analysis = lambda _sid: None
        orig_enqueue_sub = submission_service.enqueue_ingestion
        submission_service.enqueue_ingestion = lambda _sid: None

        results: list[CaseEvalResult] = []
        try:
            for idx, (gt_path, truth) in enumerate(cases):
                usage, usage_token = begin_llm_recording()
                t0 = time.perf_counter()
                case_id = str(truth["case_id"])
                decl = truth["declared"]
                file_specs, expected_mismatch = _case_files_for_mode(gt_path, truth, upload_mode)

                async with session_factory() as db:
                    app_view = await create_application(
                        db,
                        data=LoanApplicationCreate(**decl),
                        reviewer=intake,
                    )
                    app_id = app_view.id
                    sub_view = await open_submission(db, application_id=app_id, reviewer=intake)
                    sub_id = sub_view.id
                    for doc_path, decl_type in file_specs:
                        presigned = await submission_service.create_presigned_upload(
                            db,
                            application_id=app_id,
                            submission_id=sub_id,
                            reviewer=intake,
                            original_filename=doc_path.name,
                            content_type=_infer_content_type(doc_path),
                            declared_doc_type=decl_type,
                        )
                        key = presigned["upload"]["fields"]["key"]
                        fake_s3.objects[key] = doc_path.read_bytes()
                    await submission_service.complete_submission(
                        db, application_id=app_id, submission_id=sub_id, reviewer=intake
                    )

                await ingestion_service.ingest_submission(
                    sub_id,
                    session_factory=session_factory,
                    temp_root=tmp_root,
                    pipeline=SplitterPipeline(
                        llm_factory=lambda: splitter_llm,
                        vision_llm_factory=lambda: vision_llm,
                    ),
                    on_processed=lambda _id: None,
                )
                start_res = await start_analysis_run(session_factory, sub_id)
                if start_res.run_id is None:
                    # The pipeline refused the pack (e.g. no readable text). That is a real
                    # outcome, not a harness error: score it as a case that never reached an
                    # underwriter instead of aborting the whole evaluation.
                    logger.warning("Case %s did not reach analysis: %s", case_id, start_res.reason)
                    end_llm_recording(usage_token)
                    results.append(
                        replace(
                            _rejected_case_result(
                                truth,
                                duration=Decimal(str(round(time.perf_counter() - t0, 4))),
                                reason=str(start_res.reason),
                            ),
                            **summarize_case_usage(usage.records, pricing),
                        )
                    )
                    continue
                await execute_analysis(start_res.run_id, fresh=True, graph=graph)
                elapsed = Decimal(str(round(time.perf_counter() - t0, 4)))

                async with session_factory() as db:
                    app_row = (
                        await db.execute(
                            select(LoanApplication).where(LoanApplication.id == app_id)
                        )
                    ).scalar_one()
                    run_row = (
                        await db.execute(
                            select(AnalysisRun).where(AnalysisRun.id == start_res.run_id)
                        )
                    ).scalar_one()
                    pages = list(
                        (
                            await db.execute(
                                select(SubmissionPage).where(SubmissionPage.submission_id == sub_id)
                            )
                        ).scalars()
                    )
                    docs = list(
                        (
                            await db.execute(
                                select(Document).where(Document.submission_id == sub_id)
                            )
                        ).scalars()
                    )
                    txns = list(
                        (
                            await db.execute(
                                select(BankTransaction).where(
                                    BankTransaction.submission_id == sub_id
                                )
                            )
                        ).scalars()
                    )
                    cls_rows = list(
                        (
                            await db.execute(
                                select(TransactionClassification).where(
                                    TransactionClassification.analysis_run_id == run_row.id
                                )
                            )
                        ).scalars()
                    )
                    metrics = list(
                        (
                            await db.execute(
                                select(AnalysisMetric).where(
                                    AnalysisMetric.analysis_run_id == run_row.id
                                )
                            )
                        ).scalars()
                    )
                    findings = list(
                        (
                            await db.execute(
                                select(Finding).where(Finding.analysis_run_id == run_row.id)
                            )
                        ).scalars()
                    )
                    memo = (
                        (
                            await db.execute(
                                select(CreditMemo)
                                .where(CreditMemo.analysis_run_id == run_row.id)
                                .order_by(CreditMemo.version.desc())
                            )
                        )
                        .scalars()
                        .first()
                    )

                cls_by_txn = {c.transaction_id: str(c.category) for c in cls_rows}
                held_out_flag = bool(truth.get("held_out_layout"))
                bank_doc_ids = {
                    d.id for d in docs if d.doc_type == str(DocumentType.BANK_STATEMENT)
                }
                pred_txns_eval = [
                    {
                        "id": str(t.id),
                        "document_id": str(t.document_id),
                        "row_index": t.row_index,
                        "page_number": t.page_number,
                        "txn_date": t.txn_date.isoformat(),
                        "direction": t.direction,
                        "amount": str(t.amount),
                        "balance_check_ok": t.balance_check_ok,
                        "category": cls_by_txn.get(t.id, str(TxnCategory.UNCLASSIFIED)),
                        "held_out": held_out_flag and t.document_id in bank_doc_ids,
                    }
                    for t in txns
                ]
                pred_metrics_map = {m.metric_key: m.value for m in metrics if m.period is None}
                pred_findings = [
                    {
                        "code": f.code,
                        "severity": f.severity,
                        "source": f.source,
                        "citations": f.citations,
                        "values": f.values,
                    }
                    for f in findings
                ]
                label_detected = (
                    any(f["code"] == "FND_DOC_TYPE_MISMATCH" for f in pred_findings)
                    if upload_mode == "per_doc"
                    else None
                )
                results.append(
                    evaluate_case(
                        CaseEvaluationInput(
                            case_id=case_id,
                            personas=list(truth.get("personas", [])),
                            layout=str(truth.get("layout", "UNKNOWN")),
                            held_out_layout=held_out_flag,
                            duration_seconds=elapsed,
                            reached_human_gate=(
                                app_row.status == str(ApplicationStatus.IN_REVIEW)
                                and run_row.status == "AWAITING_DECISION"
                            ),
                            gt_pages=list(truth.get("pages", [])),
                            pred_pages=[
                                {
                                    "page_number": p.page_number,
                                    "detected_type": p.detected_type,
                                    "has_text_layer": p.has_text_layer,
                                    "text_method": p.text_method,
                                }
                                for p in pages
                            ],
                            gt_transactions=list(truth.get("transactions", [])),
                            pred_transactions=pred_txns_eval,
                            gt_expected_metrics=dict(truth.get("expected_metrics", {})),
                            pred_metrics=pred_metrics_map,
                            gt_planted_anomalies=list(truth.get("planted_anomalies", [])),
                            gt_expected_incidental=list(truth.get("expected_incidental", [])),
                            pred_findings=pred_findings,
                            valid_page_numbers={p.page_number for p in pages},
                            valid_document_ids={str(d.id) for d in docs},
                            txn_pages_by_id={str(t.id): t.page_number for t in txns},
                            memo_markdown=memo.content_markdown if memo else None,
                            memo_hash=memo.content_hash if memo else None,
                            allowed_inr_values=_allowed_memo_inr(
                                app_row.declared_monthly_revenue,
                                app_row.declared_existing_emi_total or Decimal("0"),
                                app_row.declared_annual_turnover,
                                pred_metrics_map,
                                requested_amount=app_row.requested_amount,
                                findings=findings,
                            ),
                            label_mismatch_expected=expected_mismatch,
                            label_mismatch_detected=label_detected,
                        )
                    )
                )
                end_llm_recording(usage_token)
                results[-1] = replace(results[-1], **summarize_case_usage(usage.records, pricing))
                if sleep_seconds > 0 and idx + 1 < len(cases):
                    await asyncio.sleep(sleep_seconds)

            # SC-10: verify real hash-chained ledger integrity + tamper detection in memory copy.
            async with session_factory() as db:
                chain_res = await verify_events_chain(db)
                audit_intact = bool(chain_res.get("chain_intact"))
                first_event = (
                    (await db.execute(select(AuditEvent).order_by(AuditEvent.seq.asc())))
                    .scalars()
                    .first()
                )
                tamper_detected = False
                if first_event is not None:
                    tampered_payload = copy.deepcopy(dict(first_event.payload or {}))
                    tampered_payload["_tampered"] = True
                    tamper_detected = (
                        compute_payload_hash(tampered_payload) != first_event.payload_hash
                    )
        finally:
            ingestion_service.enqueue_analysis = orig_enqueue_analysis
            submission_service.enqueue_ingestion = orig_enqueue_sub
        return results, audit_intact, tamper_detected
    finally:
        storage_mod.s3_client = orig_s3
        await engine.dispose()


def _log_mlflow_if_available(summary: dict[str, Any], metadata: dict[str, Any]) -> None:
    uri = settings.MLFLOW_TRACKING_URI
    if not uri:
        return
    try:
        if uri.startswith("http"):
            import requests

            requests.get(f"{uri.rstrip('/')}/api/2.0/mlflow/experiments/list", timeout=1.0)
        import mlflow

        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment("loanlens-eval")
        with mlflow.start_run(run_name=f"{metadata['dataset_name']}_{metadata['llm_mode']}"):
            mlflow.log_params(
                {
                    "dataset_name": metadata["dataset_name"],
                    "llm_mode": metadata["llm_mode"],
                    "llm_provider": metadata["llm_provider"],
                    "llm_model": metadata["llm_model"] or "none",
                    "upload_mode": metadata["upload_mode"],
                    "policy_version": metadata["policy_version"],
                    "dataset_split": metadata.get("dataset_split") or "none",
                    "dataset_sha256": (metadata.get("dataset_sha256") or "none")[:16],
                }
            )
            for sc in summary["sc_results"]:
                if sc["actual"] is not None:
                    mlflow.log_metric(sc["id"].lower().replace("-", "_"), float(sc["actual"]))
            cost = summary.get("cost") or {}
            if cost.get("inr_per_case_mean") is not None:
                mlflow.log_metric("inr_per_case_mean", float(cost["inr_per_case_mean"]))
            mlflow.log_metric("llm_calls_total", float(cost.get("llm_calls_total") or 0))
    except Exception as exc:
        logger.info("MLflow logging skipped (%s).", type(exc).__name__)


def run_evaluation(
    *,
    dataset_dir: Path,
    llm_mode: str = "stub",
    upload_mode: str = "combined",
    limit: int | None = None,
    tag: str | None = None,
    eval_db_url: str | None = None,
    schema: str | None = None,
    reports_dir: Path = Path("eval/reports"),
    sleep_seconds: float = 0.0,
    llm_override: Callable[[str], Any | None] | None = None,
    allow_modified_dataset: bool = False,
    pricing_path: Path = DEFAULT_PRICING_PATH,
) -> tuple[dict[str, Any], Path, Path]:
    """Run M15 evaluation across `dataset_dir` and write Markdown + JSON reports."""
    dataset_identity = verify_dataset(dataset_dir, allow_modified=allow_modified_dataset)
    pricing = load_pricing(pricing_path)
    cases = _load_cases(dataset_dir, limit)
    loaded_profiles = load_profiles_from_dir(PROFILES_DIR)
    wc_loaded = next(p for p in loaded_profiles if p.spec.profile_key == "working_capital_small")
    now = datetime.now(UTC)
    profile_row = PolicyProfile(
        id=make_synthetic_uuid("policy:working_capital_small"),
        profile_key=wc_loaded.spec.profile_key,
        version=wc_loaded.spec.version,
        name=wc_loaded.spec.name,
        content=wc_loaded.content,
        content_hash=wc_loaded.content_hash,
        is_active=True,
        loaded_at=now,
    )

    if llm_override is not None:
        splitter_llm = llm_override("splitter")
        classifier_llm = llm_override("classifier")
        vision_llm = llm_override("vision")
        provider, model = ("custom-stub", "custom-stub")
    elif llm_mode == "real":
        splitter_llm = get_llm("splitter")
        classifier_llm = get_llm("classifier")
        vision_llm = get_vision_llm()
        provider, model = llm_identity()
    else:
        splitter_llm = None
        classifier_llm = None
        vision_llm = None
        provider, model = ("stub", None)

    resolved_db = eval_db_url or settings.EVAL_DATABASE_URL
    audit_intact: bool | None = None
    tamper_detected: bool | None = None
    if resolved_db:
        tmp_dir = Path("uploads/eval_tmp")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        case_results, audit_intact, tamper_detected = asyncio.run(
            _run_db_eval(
                cases=cases,
                eval_db_url=resolved_db,
                schema=schema,
                splitter_llm=splitter_llm,
                classifier_llm=classifier_llm,
                vision_llm=vision_llm,
                upload_mode=upload_mode,
                sleep_seconds=sleep_seconds,
                tmp_root=tmp_dir,
                pricing=pricing,
            )
        )
    else:
        vision_cache = InMemoryTranscriptionCache()
        case_results = []
        for idx, (gt_path, truth) in enumerate(cases):
            usage, usage_token = begin_llm_recording()
            case_results.append(
                evaluate_case_in_memory(
                    gt_path=gt_path,
                    truth=truth,
                    spec=wc_loaded.spec,
                    profile_row=profile_row,
                    splitter_llm=splitter_llm,
                    classifier_llm=classifier_llm,
                    vision_llm=vision_llm,
                    vision_cache=vision_cache,
                    upload_mode=upload_mode,
                )
            )
            end_llm_recording(usage_token)
            case_results[-1] = replace(
                case_results[-1], **summarize_case_usage(usage.records, pricing)
            )
            if sleep_seconds > 0 and idx + 1 < len(cases):
                time.sleep(sleep_seconds)

    summary = aggregate_evaluation(
        case_results,
        audit_chain_intact=audit_intact,
        tamper_detected=tamper_detected,
    )
    metadata = {
        "generated_at": now.isoformat(),
        "dataset_name": dataset_dir.name,
        "dataset_path": str(dataset_dir),
        "llm_mode": llm_mode,
        "llm_provider": provider,
        "llm_model": model,
        "upload_mode": upload_mode,
        "policy_profile_key": wc_loaded.spec.profile_key,
        "policy_version": wc_loaded.spec.version,
        "policy_hash": wc_loaded.content_hash,
        "prompt_versions": prompt_versions(),
        "git_commit": _git_commit_short(),
        "tag": tag,
        "db_backed": bool(resolved_db),
        "case_limit": limit,
        **dataset_identity.as_metadata(),
        **pricing.as_metadata(),
    }
    md_path, json_path = write_eval_reports(summary, metadata, out_dir=reports_dir)
    _log_mlflow_if_available(summary, metadata)
    return summary, md_path, json_path


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser(description="LoanLens Evaluation Harness (M15)")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--llm", choices=["real", "stub"], default="stub")
    parser.add_argument("--mode", choices=["combined", "per_doc"], default="combined")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--tag", type=str, default=None)
    parser.add_argument("--eval-db-url", type=str, default=None)
    parser.add_argument("--schema", type=str, default=None)
    parser.add_argument("--sleep-seconds", type=float, default=0.0)
    parser.add_argument("--reports-dir", type=Path, default=Path("eval/reports"))
    parser.add_argument(
        "--allow-modified-dataset",
        action="store_true",
        help="Run even if files differ from dataset.json checksums (debugging only).",
    )
    parser.add_argument("--pricing", type=Path, default=DEFAULT_PRICING_PATH)
    args = parser.parse_args()

    summary, md_path, json_path = run_evaluation(
        dataset_dir=args.dataset,
        llm_mode=args.llm,
        upload_mode=args.mode,
        limit=args.limit,
        tag=args.tag,
        eval_db_url=args.eval_db_url,
        schema=args.schema,
        sleep_seconds=args.sleep_seconds,
        reports_dir=args.reports_dir,
        allow_modified_dataset=args.allow_modified_dataset,
        pricing_path=args.pricing,
    )
    print(f"Evaluated {summary['case_count']} cases -> {md_path} ({json_path})")
    for row in summary["sc_results"]:
        actual_val = row["actual"] or "N/A"
        print(f"  {row['id']:5s} {row['measure']:44s} = {actual_val} (target {row['target']})")


if __name__ == "__main__":
    main()
