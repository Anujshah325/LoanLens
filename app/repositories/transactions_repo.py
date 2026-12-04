"""
app/repositories/transactions_repo.py
-------------------------------------
SQL-only repositories and ORM models for `bank_transactions` (M06)
and `transaction_classifications` (M07).
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    and_,
    delete,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

_TXN_CATEGORIES_SQL = (
    "'OPERATING_REVENUE', 'OWNER_CAPITAL', 'LOAN_DISBURSAL', 'SELF_TRANSFER', "
    "'RELATED_PARTY_CREDIT', 'CASH_DEPOSIT', 'REFUND_REVERSAL', 'INTEREST_INCOME', "
    "'OTHER_CREDIT', 'EMI_REPAYMENT', 'SUPPLIER_PAYMENT', 'SALARY_PAYROLL', "
    "'TAX_PAYMENT', 'RENT_UTILITIES', 'CASH_WITHDRAWAL', 'RELATED_PARTY_DEBIT', "
    "'SELF_TRANSFER_OUT', 'BANK_CHARGES', 'BOUNCE_RETURN', 'OTHER_DEBIT', 'UNCLASSIFIED'"
)


class BankTransaction(Base):
    """Extracted bank statement transaction row."""

    __tablename__ = "bank_transactions"
    __table_args__ = (
        UniqueConstraint("document_id", "row_index", name="uq_bank_transactions_doc_row"),
        CheckConstraint("direction IN ('CREDIT', 'DEBIT')", name="ck_bank_transactions_direction"),
        CheckConstraint("amount > 0", name="ck_bank_transactions_amount_pos"),
        Index("ix_bank_transactions_document_id", "document_id"),
        Index("ix_bank_transactions_submission_id", "submission_id"),
        Index("ix_bank_transactions_sub_txn_date", "submission_id", "txn_date"),
        Index("ix_bank_transactions_counterparty_key", "counterparty_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    submission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("submissions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    value_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    narration: Mapped[str] = mapped_column(Text, nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    direction: Mapped[str] = mapped_column(String(6), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    balance: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    balance_check_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    counterparty_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    rule_tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)


class TransactionClassification(Base):
    """Per-run transaction category assigned by rules or LLM (M07)."""

    __tablename__ = "transaction_classifications"
    __table_args__ = (
        UniqueConstraint(
            "analysis_run_id",
            "transaction_id",
            name="uq_txn_classifications_run_txn",
        ),
        CheckConstraint(
            f"category IN ({_TXN_CATEGORIES_SQL})",
            name="ck_txn_classifications_category",
        ),
        CheckConstraint(
            "method IN ('RULE', 'LLM', 'NONE')",
            name="ck_txn_classifications_method",
        ),
        Index("ix_txn_classifications_analysis_run_id", "analysis_run_id"),
        Index("ix_txn_classifications_transaction_id", "transaction_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bank_transactions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    category: Mapped[str] = mapped_column(String(30), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), nullable=False)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(20), nullable=True)


async def insert_bank_transactions(
    db: AsyncSession, txns: list[BankTransaction]
) -> list[BankTransaction]:
    """Insert BankTransaction rows into the session and flush."""
    db.add_all(txns)
    await db.flush()
    return txns


async def list_transactions_for_submission(
    db: AsyncSession,
    submission_id: uuid.UUID,
    *,
    direction: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
) -> list[BankTransaction]:
    """List bank transactions for a submission ordered by txn_date ASC, row_index ASC."""
    stmt = select(BankTransaction).where(BankTransaction.submission_id == submission_id)
    if direction is not None:
        stmt = stmt.where(BankTransaction.direction == direction)
    if from_date is not None:
        stmt = stmt.where(BankTransaction.txn_date >= from_date)
    if to_date is not None:
        stmt = stmt.where(BankTransaction.txn_date <= to_date)
    stmt = stmt.order_by(BankTransaction.txn_date.asc(), BankTransaction.row_index.asc())
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def insert_transaction_classifications(
    db: AsyncSession, items: list[TransactionClassification]
) -> list[TransactionClassification]:
    """Insert TransactionClassification rows into the session and flush."""
    db.add_all(items)
    await db.flush()
    return items


async def list_classifications_for_run(
    db: AsyncSession, analysis_run_id: uuid.UUID
) -> list[TransactionClassification]:
    """List all transaction classifications for an analysis run."""
    stmt = select(TransactionClassification).where(
        TransactionClassification.analysis_run_id == analysis_run_id
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def list_classified_transactions_page(
    db: AsyncSession,
    *,
    submission_id: uuid.UUID,
    analysis_run_id: uuid.UUID,
    category: str | None = None,
    direction: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    limit: int = 50,
    cursor_txn_date: date | None = None,
    cursor_row_index: int | None = None,
) -> list[tuple[BankTransaction, TransactionClassification | None]]:
    """List bank transactions paired with per-run classification and cursor pagination."""
    stmt = (
        select(BankTransaction, TransactionClassification)
        .outerjoin(
            TransactionClassification,
            and_(
                TransactionClassification.transaction_id == BankTransaction.id,
                TransactionClassification.analysis_run_id == analysis_run_id,
            ),
        )
        .where(BankTransaction.submission_id == submission_id)
    )
    if direction is not None:
        stmt = stmt.where(BankTransaction.direction == direction)
    if from_date is not None:
        stmt = stmt.where(BankTransaction.txn_date >= from_date)
    if to_date is not None:
        stmt = stmt.where(BankTransaction.txn_date <= to_date)
    if category is not None:
        if category == "UNCLASSIFIED":
            stmt = stmt.where(
                or_(
                    TransactionClassification.category == "UNCLASSIFIED",
                    TransactionClassification.id.is_(None),
                )
            )
        else:
            stmt = stmt.where(TransactionClassification.category == category)
    if cursor_txn_date is not None and cursor_row_index is not None:
        stmt = stmt.where(
            or_(
                BankTransaction.txn_date > cursor_txn_date,
                and_(
                    BankTransaction.txn_date == cursor_txn_date,
                    BankTransaction.row_index > cursor_row_index,
                ),
            )
        )
    stmt = stmt.order_by(BankTransaction.txn_date.asc(), BankTransaction.row_index.asc()).limit(
        limit
    )
    result = await db.execute(stmt)
    return list(result.all())


async def replace_document_transactions(
    db: AsyncSession, document_id: uuid.UUID, rows: list[dict[str, Any]]
) -> None:
    """Idempotent write of one document's rows: upsert on (document_id, row_index), then drop
    rows beyond the new count (left by an earlier run of the same in-progress submission)."""
    for start in range(0, len(rows), 500):
        chunk = rows[start : start + 500]
        stmt = pg_insert(BankTransaction).values(chunk)
        updatable = {
            c: stmt.excluded[c] for c in chunk[0] if c not in ("id", "document_id", "row_index")
        }
        await db.execute(
            stmt.on_conflict_do_update(constraint="uq_bank_transactions_doc_row", set_=updatable)
        )
    await db.execute(
        delete(BankTransaction).where(
            BankTransaction.document_id == document_id,
            BankTransaction.row_index > len(rows),
        )
    )
