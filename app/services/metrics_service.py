"""
app/services/metrics_service.py
-------------------------------
Builds the financial engine's input from the database for one analysis run, runs the pure
engine (M08) and stores the metrics in `analysis_metrics`. Called by the workflow (P1-11).
"""

import logging
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MetricUnit, TxnCategory, TxnDirection
from app.engine.inputs import (
    ClassifiedTxn,
    DeclaredFigures,
    Metric,
    MetricParams,
    MetricsInput,
    StatementSummary,
)
from app.engine.metrics import compute_metrics
from app.engine.policy import PolicyProfileSpec
from app.repositories.analysis_repo import AnalysisMetric
from app.repositories.applications_repo import get_application_by_id
from app.repositories.documents_repo import list_documents_for_submission
from app.repositories.transactions_repo import BankTransaction, TransactionClassification

logger = logging.getLogger(__name__)

METRIC_ID_NAMESPACE = uuid.UUID("5e2b7c9a-0d41-4f86-b3a7-1c9e8f2d6a05")
# Statements whose rows feed the metrics. FAILED (< partial threshold of balance-checked rows)
# and SKIPPED (e.g. duplicate statement) documents are excluded; M09 flags them (D-048).
USABLE_EXTRACTION = frozenset({"EXTRACTED", "PARTIAL"})
_Q = {MetricUnit.INR: Decimal("0.01"), MetricUnit.RATIO: Decimal("0.000001")}


def params_from_profile(spec: PolicyProfileSpec) -> MetricParams:
    m = spec.metrics
    return MetricParams(
        analysis_window_months=m.analysis_window_months,
        min_months_required=m.min_months_required,
        count_cash_deposits_as_revenue=m.count_cash_deposits_as_revenue,
        income_margin_ratio=m.income_margin_ratio,
        emi_min_occurrences=m.emi_min_occurrences,
        emi_amount_tolerance_pct=m.emi_amount_tolerance_pct,
        round_trip_days=m.round_trip_days,
        round_trip_tolerance_pct=m.round_trip_tolerance_pct,
        round_trip_min_amount=m.round_trip_min_amount,
        default_interest_rate_annual=spec.default_interest_rate_annual,
    )


def _date(value: Any) -> date | None:
    return date.fromisoformat(value) if value else None


def _dec(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


async def build_metrics_input(
    db: AsyncSession,
    *,
    analysis_run_id: uuid.UUID,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    spec: PolicyProfileSpec,
) -> tuple[MetricsInput, list[uuid.UUID]]:
    """Engine input for this run, plus the ids of bank statements left out (FAILED/SKIPPED).
    Transactions without a classification for the run count as UNCLASSIFIED."""
    app_row = await get_application_by_id(db, application_id)
    if app_row is None:
        raise ValueError(f"Application {application_id} not found")
    declared = DeclaredFigures(
        requested_amount=app_row.requested_amount,
        requested_tenure_months=app_row.requested_tenure_months,
        requested_interest_rate_annual=app_row.requested_interest_rate_annual,
        declared_monthly_revenue=app_row.declared_monthly_revenue,
        declared_existing_emi_total=app_row.declared_existing_emi_total,
    )
    statements: list[StatementSummary] = []
    excluded: list[uuid.UUID] = []
    for doc in await list_documents_for_submission(db, submission_id):
        if doc.doc_type != "BANK_STATEMENT":
            continue
        if doc.extraction_status not in USABLE_EXTRACTION:
            excluded.append(doc.id)
            continue
        s = doc.extraction_summary
        statements.append(
            StatementSummary(
                document_id=doc.id,
                account=s.get("account_number_masked"),
                period_start=_date(s.get("period_start")),
                period_end=_date(s.get("period_end")),
                opening_balance=_dec(s.get("opening_balance")),
                closing_balance=_dec(s.get("closing_balance")),
                rows_balance_ok=int(s.get("rows_balance_ok") or 0),
                rows_balance_failed=int(s.get("rows_balance_failed") or 0),
            )
        )
    usable = {s.document_id for s in statements}
    rows = await db.execute(
        select(BankTransaction, TransactionClassification.category)
        .outerjoin(
            TransactionClassification,
            (TransactionClassification.transaction_id == BankTransaction.id)
            & (TransactionClassification.analysis_run_id == analysis_run_id),
        )
        .where(BankTransaction.submission_id == submission_id)
        .order_by(BankTransaction.document_id, BankTransaction.row_index)
    )
    txns = [
        ClassifiedTxn(
            id=t.id,
            document_id=t.document_id,
            row_index=t.row_index,
            page_number=t.page_number,
            txn_date=t.txn_date,
            direction=TxnDirection(t.direction),
            amount=t.amount,
            balance=t.balance,
            category=TxnCategory(category) if category else TxnCategory.UNCLASSIFIED,
            counterparty_key=t.counterparty_key,
            rule_tags=tuple(t.rule_tags or ()),
        )
        for t, category in rows.all()
        if t.document_id in usable
    ]
    return MetricsInput(declared, txns, statements, params_from_profile(spec)), excluded


def quantise(metric: Metric) -> Decimal | None:
    """Persistence rounding (M08 §2): INR 2 dp, ratios 6 dp, counts/months/days whole."""
    if metric.value is None:
        return None
    step = _Q.get(metric.unit, Decimal("1"))
    return metric.value.quantize(step)


async def persist_metrics(
    db: AsyncSession, analysis_run_id: uuid.UUID, metrics: list[Metric]
) -> None:
    """Replace this run's metrics (derived data; a recomputation must not leave stale rows).
    Not committed."""
    await db.execute(
        delete(AnalysisMetric).where(AnalysisMetric.analysis_run_id == analysis_run_id)
    )
    db.add_all(
        AnalysisMetric(
            id=uuid.uuid5(METRIC_ID_NAMESPACE, f"{analysis_run_id}:{m.key}:{m.period or ''}"),
            analysis_run_id=analysis_run_id,
            metric_key=m.key,
            period=m.period,
            value=quantise(m),
            unit=str(m.unit),
            details=m.details,
        )
        for m in metrics
    )
    await db.flush()


async def compute_and_store_metrics(
    db: AsyncSession,
    *,
    analysis_run_id: uuid.UUID,
    application_id: uuid.UUID,
    submission_id: uuid.UUID,
    spec: PolicyProfileSpec,
) -> list[Metric]:
    """Build input → compute (pure) → store. Returns the unrounded metrics."""
    inp, excluded = await build_metrics_input(
        db,
        analysis_run_id=analysis_run_id,
        application_id=application_id,
        submission_id=submission_id,
        spec=spec,
    )
    metrics = compute_metrics(inp)
    if excluded:
        metrics = [
            Metric(
                m.key,
                m.value,
                m.unit,
                m.period,
                {**m.details, "excluded_statements": [str(i) for i in excluded]},
            )
            if m.key == "window_months"
            else m
            for m in metrics
        ]
    await persist_metrics(db, analysis_run_id, metrics)
    logger.info(
        "Stored %d metric(s) for run %s (%d statement(s) excluded)",
        len(metrics),
        analysis_run_id,
        len(excluded),
        extra={"analysis_run_id": str(analysis_run_id)},
    )
    return metrics
