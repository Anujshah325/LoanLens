"""Baseline legacy schema (document_evidence, strict_audit_ledger, pgcrypto, audit trigger).

Revision ID: 20261201_1820
Revises:
Create Date: 2026-12-01 18:20:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261201_1820"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create legacy schema, pgcrypto extension, and strict_audit_ledger trigger."""
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    op.create_table(
        "document_evidence",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("borrower_id", sa.String(length=255), nullable=False),
        sa.Column("document_type", sa.String(length=100), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=True),
        sa.Column("file_checksum", sa.String(length=64), nullable=True),
        sa.Column(
            "structured_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column(
            "status",
            sa.String(length=50),
            nullable=False,
            server_default=sa.text("'PROCESSING'"),
        ),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_document_evidence_borrower_id",
        "document_evidence",
        ["borrower_id"],
        unique=False,
    )
    op.create_index(
        "ix_document_evidence_extracted_at",
        "document_evidence",
        ["extracted_at"],
        unique=False,
    )

    op.create_table(
        "strict_audit_ledger",
        sa.Column("seq", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("workflow_thread_id", sa.Text(), nullable=False),
        sa.Column("borrower_id", sa.String(length=255), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action_type", sa.Text(), nullable=False),
        sa.Column("risk_tier", sa.Integer(), nullable=False),
        sa.Column(
            "proposed_diff", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("ai_reasoning", sa.Text(), nullable=False),
        sa.Column("human_reviewer_id", sa.String(length=255), nullable=True),
        sa.Column("human_decision", sa.Text(), nullable=False),
        sa.Column(
            "file_checksum",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'N/A'"),
        ),
        sa.Column("prev_hash", sa.Text(), nullable=True),
        sa.Column("self_hash", sa.Text(), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["document_evidence.id"]),
        sa.PrimaryKeyConstraint("seq"),
    )
    op.create_index(
        "ix_strict_audit_ledger_borrower_id",
        "strict_audit_ledger",
        ["borrower_id"],
        unique=False,
    )
    op.create_index(
        "ix_strict_audit_ledger_workflow_thread_id",
        "strict_audit_ledger",
        ["workflow_thread_id"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION generate_audit_hash()
        RETURNS trigger AS $$
        DECLARE
            last_hash TEXT;
        BEGIN
            SELECT self_hash INTO last_hash
            FROM strict_audit_ledger
            ORDER BY seq DESC
            LIMIT 1;

            IF last_hash IS NULL THEN
                NEW.prev_hash := '0000000000000000000000000000000000000000000000000000000000000000';
            ELSE
                NEW.prev_hash := last_hash;
            END IF;

            NEW.self_hash := encode(digest(
                NEW.workflow_thread_id ||
                NEW.action_type ||
                COALESCE(NEW.human_reviewer_id, '') ||
                NEW.human_decision ||
                NEW.file_checksum ||
                COALESCE(NEW.document_id::text, '') ||
                NEW.prev_hash,
                'sha256'
            ), 'hex');

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_hash_trigger
        BEFORE INSERT ON strict_audit_ledger
        FOR EACH ROW EXECUTE PROCEDURE generate_audit_hash()
        """
    )


def downgrade() -> None:
    """Drop legacy audit trigger, function, and baseline tables."""
    op.execute("DROP TRIGGER IF EXISTS audit_hash_trigger ON strict_audit_ledger")
    op.execute("DROP FUNCTION IF EXISTS generate_audit_hash()")
    op.drop_index(
        "ix_strict_audit_ledger_workflow_thread_id", table_name="strict_audit_ledger"
    )
    op.drop_index("ix_strict_audit_ledger_borrower_id", table_name="strict_audit_ledger")
    op.drop_table("strict_audit_ledger")
    op.drop_index("ix_document_evidence_extracted_at", table_name="document_evidence")
    op.drop_index("ix_document_evidence_borrower_id", table_name="document_evidence")
    op.drop_table("document_evidence")
