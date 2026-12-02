"""Add Phase-1 tables (policy_profiles through credit_memos) (P1-01).

Revision ID: 20261201_2255
Revises: 20261201_1845
Create Date: 2026-12-01 22:55:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261201_2255"
down_revision: str | Sequence[str] | None = "20261201_1845"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DOC_TYPES_SQL = (
    "'BANK_STATEMENT', 'GST_RETURN', 'ITR', 'FINANCIAL_STATEMENT', "
    "'BUREAU_REPORT', 'KYC', 'LOAN_STATEMENT', 'APPLICATION_FORM', 'OTHER', 'UNKNOWN'"
)

_TXN_CATEGORIES_SQL = (
    "'OPERATING_REVENUE', 'OWNER_CAPITAL', 'LOAN_DISBURSAL', 'SELF_TRANSFER', "
    "'RELATED_PARTY_CREDIT', 'CASH_DEPOSIT', 'REFUND_REVERSAL', 'INTEREST_INCOME', "
    "'OTHER_CREDIT', 'EMI_REPAYMENT', 'SUPPLIER_PAYMENT', 'SALARY_PAYROLL', "
    "'TAX_PAYMENT', 'RENT_UTILITIES', 'CASH_WITHDRAWAL', 'RELATED_PARTY_DEBIT', "
    "'SELF_TRANSFER_OUT', 'BANK_CHARGES', 'BOUNCE_RETURN', 'OTHER_DEBIT', 'UNCLASSIFIED'"
)


def upgrade() -> None:
    """Create all 13 Phase-1 tables with CHECK constraints, indexes, and RESTRICT FKs."""
    # 1. policy_profiles (M11)
    op.create_table(
        "policy_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("profile_key", sa.String(length=100), nullable=False),
        sa.Column("version", sa.String(length=20), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_policy_profiles"),
        sa.UniqueConstraint("profile_key", "version", name="uq_policy_profiles_key_version"),
    )
    op.create_index("ix_policy_profiles_profile_key", "policy_profiles", ["profile_key"])
    op.create_index(
        "uq_policy_profiles_one_active",
        "policy_profiles",
        ["profile_key"],
        unique=True,
        postgresql_where=sa.text("is_active IS TRUE"),
    )

    # 2. loan_applications (M03)
    op.create_table(
        "loan_applications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("external_ref", sa.String(length=100), nullable=True),
        sa.Column("policy_profile_key", sa.String(length=100), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("business_name", sa.String(length=300), nullable=False),
        sa.Column("applicant_name", sa.String(length=200), nullable=False),
        sa.Column("declared_pan", sa.String(length=10), nullable=True),
        sa.Column("declared_gstin", sa.String(length=15), nullable=True),
        sa.Column("requested_amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("requested_tenure_months", sa.Integer(), nullable=False),
        sa.Column("requested_interest_rate_annual", sa.Numeric(9, 6), nullable=True),
        sa.Column("declared_monthly_revenue", sa.Numeric(18, 2), nullable=False),
        sa.Column("declared_annual_turnover", sa.Numeric(18, 2), nullable=True),
        sa.Column(
            "declared_existing_emi_total",
            sa.Numeric(18, 2),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("loan_purpose", sa.String(length=500), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'SUBMITTED', 'PROCESSING', 'IN_REVIEW', "
            "'REFERRED_FOR_SANCTION', 'REJECTED', 'FAILED')",
            name="ck_loan_applications_status",
        ),
        sa.CheckConstraint("requested_amount > 0", name="ck_loan_applications_amount_pos"),
        sa.CheckConstraint("requested_tenure_months > 0", name="ck_loan_applications_tenure_pos"),
        sa.CheckConstraint(
            "declared_monthly_revenue >= 0", name="ck_loan_applications_revenue_nonneg"
        ),
        sa.CheckConstraint(
            "declared_existing_emi_total >= 0", name="ck_loan_applications_emi_nonneg"
        ),
        sa.ForeignKeyConstraint(["created_by"], ["reviewers.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_loan_applications"),
        sa.UniqueConstraint("external_ref", name="uq_loan_applications_external_ref"),
    )
    op.create_index(
        "ix_loan_applications_status_created_at",
        "loan_applications",
        ["status", "created_at"],
    )
    op.create_index("ix_loan_applications_created_by", "loan_applications", ["created_by"])

    # 3. submissions (M04)
    op.create_table(
        "submissions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("application_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("carried_forward_from", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("set_checksum", sa.String(length=64), nullable=True),
        sa.Column("failure_code", sa.String(length=60), nullable=True),
        sa.Column("failure_message", sa.Text(), nullable=True),
        sa.Column("uploaded_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING_UPLOAD', 'RECEIVED', 'PROCESSING', 'PROCESSED', "
            "'FAILED', 'SUPERSEDED')",
            name="ck_submissions_status",
        ),
        sa.ForeignKeyConstraint(["application_id"], ["loan_applications.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["carried_forward_from"], ["submissions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["uploaded_by"], ["reviewers.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_submissions"),
        sa.UniqueConstraint("application_id", "version_no", name="uq_submissions_app_version"),
    )
    op.create_index("ix_submissions_application_id", "submissions", ["application_id"])
    op.create_index("ix_submissions_carried_forward_from", "submissions", ["carried_forward_from"])
    op.create_index("ix_submissions_uploaded_by", "submissions", ["uploaded_by"])

    # 4. submission_files (M04)
    op.create_table(
        "submission_files",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("submission_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("file_index", sa.Integer(), nullable=False),
        sa.Column("storage_key", sa.String(length=500), nullable=False),
        sa.Column("original_filename", sa.String(length=300), nullable=True),
        sa.Column("content_type", sa.String(length=50), nullable=False),
        sa.Column("declared_doc_type", sa.String(length=30), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("file_checksum", sa.String(length=64), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("first_page_number", sa.Integer(), nullable=True),
        sa.Column("failure_code", sa.String(length=60), nullable=True),
        sa.Column("carried_from_file_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            f"declared_doc_type IS NULL OR declared_doc_type IN ({_DOC_TYPES_SQL})",
            name="ck_submission_files_declared_doc_type",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING_UPLOAD', 'UPLOADED', 'VALID', 'INVALID')",
            name="ck_submission_files_status",
        ),
        sa.ForeignKeyConstraint(
            ["carried_from_file_id"], ["submission_files.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_submission_files"),
        sa.UniqueConstraint("submission_id", "file_index", name="uq_submission_files_sub_idx"),
    )
    op.create_index("ix_submission_files_submission_id", "submission_files", ["submission_id"])
    op.create_index(
        "ix_submission_files_carried_from_file_id",
        "submission_files",
        ["carried_from_file_id"],
    )

    # 5. documents (M05/M06)
    op.create_table(
        "documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("submission_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("file_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("doc_type", sa.String(length=30), nullable=False),
        sa.Column("declared_doc_type", sa.String(length=30), nullable=True),
        sa.Column("type_verified", sa.Boolean(), nullable=True),
        sa.Column("page_start", sa.Integer(), nullable=False),
        sa.Column("page_end", sa.Integer(), nullable=False),
        sa.Column("text_method", sa.String(length=15), nullable=False),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=False),
        sa.Column("extraction_status", sa.String(length=20), nullable=False),
        sa.Column(
            "extraction_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("extractor_version", sa.String(length=20), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(f"doc_type IN ({_DOC_TYPES_SQL})", name="ck_documents_doc_type"),
        sa.CheckConstraint(
            f"declared_doc_type IS NULL OR declared_doc_type IN ({_DOC_TYPES_SQL})",
            name="ck_documents_declared_doc_type",
        ),
        sa.CheckConstraint(
            "text_method IN ('PDF_TEXT', 'LLM_VISION', 'MIXED', 'NONE')",
            name="ck_documents_text_method",
        ),
        sa.CheckConstraint(
            "extraction_status IN ('PENDING', 'EXTRACTED', 'PARTIAL', 'FAILED', 'SKIPPED')",
            name="ck_documents_extraction_status",
        ),
        sa.ForeignKeyConstraint(["file_id"], ["submission_files.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_documents"),
    )
    op.create_index("ix_documents_submission_id", "documents", ["submission_id"])
    op.create_index("ix_documents_file_id", "documents", ["file_id"])

    # 6. submission_pages (M05)
    op.create_table(
        "submission_pages",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("submission_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("file_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page_in_file", sa.Integer(), nullable=False),
        sa.Column("page_text", sa.Text(), nullable=False),
        sa.Column("char_count", sa.Integer(), nullable=False),
        sa.Column("has_text_layer", sa.Boolean(), nullable=False),
        sa.Column("text_method", sa.String(length=15), nullable=False),
        sa.Column("vision_confidence", sa.Numeric(4, 3), nullable=True),
        sa.Column("vision_prompt_version", sa.String(length=20), nullable=True),
        sa.Column("detected_type", sa.String(length=30), nullable=False),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=False),
        sa.Column("method", sa.String(length=10), nullable=False),
        sa.Column("signals", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.CheckConstraint(
            "text_method IN ('PDF_TEXT', 'LLM_VISION', 'NONE')",
            name="ck_submission_pages_text_method",
        ),
        sa.CheckConstraint(
            f"detected_type IN ({_DOC_TYPES_SQL})",
            name="ck_submission_pages_detected_type",
        ),
        sa.CheckConstraint(
            "method IN ('RULE', 'LLM', 'DECLARED', 'NONE')",
            name="ck_submission_pages_method",
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["file_id"], ["submission_files.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_submission_pages"),
        sa.UniqueConstraint("submission_id", "page_number", name="uq_submission_pages_sub_page"),
    )
    op.create_index("ix_submission_pages_submission_id", "submission_pages", ["submission_id"])
    op.create_index("ix_submission_pages_file_id", "submission_pages", ["file_id"])
    op.create_index("ix_submission_pages_document_id", "submission_pages", ["document_id"])

    # 7. bank_transactions (M06)
    op.create_table(
        "bank_transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("submission_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("row_index", sa.Integer(), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("txn_date", sa.Date(), nullable=False),
        sa.Column("value_date", sa.Date(), nullable=True),
        sa.Column("narration", sa.Text(), nullable=False),
        sa.Column("reference", sa.String(length=100), nullable=True),
        sa.Column("direction", sa.String(length=6), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("balance", sa.Numeric(18, 2), nullable=True),
        sa.Column("balance_check_ok", sa.Boolean(), nullable=True),
        sa.Column("counterparty_key", sa.String(length=200), nullable=True),
        sa.Column(
            "rule_tags",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.CheckConstraint(
            "direction IN ('CREDIT', 'DEBIT')", name="ck_bank_transactions_direction"
        ),
        sa.CheckConstraint("amount > 0", name="ck_bank_transactions_amount_pos"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_bank_transactions"),
        sa.UniqueConstraint("document_id", "row_index", name="uq_bank_transactions_doc_row"),
    )
    op.create_index("ix_bank_transactions_document_id", "bank_transactions", ["document_id"])
    op.create_index("ix_bank_transactions_submission_id", "bank_transactions", ["submission_id"])
    op.create_index(
        "ix_bank_transactions_sub_txn_date",
        "bank_transactions",
        ["submission_id", "txn_date"],
    )
    op.create_index(
        "ix_bank_transactions_counterparty_key",
        "bank_transactions",
        ["counterparty_key"],
    )

    # 8. analysis_runs (M12)
    op.create_table(
        "analysis_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("application_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("submission_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("policy_profile_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("prompt_versions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("llm_provider", sa.String(length=50), nullable=True),
        sa.Column("llm_model", sa.String(length=100), nullable=True),
        sa.Column("risk_tier", sa.Integer(), nullable=True),
        sa.Column("tier_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("failure_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("awaiting_decision_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('RUNNING', 'AWAITING_DECISION', 'COMPLETED', 'FAILED', 'SUPERSEDED')",
            name="ck_analysis_runs_status",
        ),
        sa.ForeignKeyConstraint(["application_id"], ["loan_applications.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["policy_profile_id"], ["policy_profiles.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_analysis_runs"),
        sa.UniqueConstraint("thread_id", name="uq_analysis_runs_thread_id"),
    )
    op.create_index("ix_analysis_runs_application_id", "analysis_runs", ["application_id"])
    op.create_index("ix_analysis_runs_submission_id", "analysis_runs", ["submission_id"])
    op.create_index("ix_analysis_runs_policy_profile_id", "analysis_runs", ["policy_profile_id"])
    op.create_index(
        "uq_analysis_runs_one_active",
        "analysis_runs",
        ["application_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('RUNNING', 'AWAITING_DECISION')"),
    )

    # 9. transaction_classifications (M07)
    op.create_table(
        "transaction_classifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("analysis_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("transaction_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("category", sa.String(length=30), nullable=False),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=False),
        sa.Column("method", sa.String(length=10), nullable=False),
        sa.Column("prompt_version", sa.String(length=20), nullable=True),
        sa.CheckConstraint(
            f"category IN ({_TXN_CATEGORIES_SQL})",
            name="ck_txn_classifications_category",
        ),
        sa.CheckConstraint(
            "method IN ('RULE', 'LLM', 'NONE')",
            name="ck_txn_classifications_method",
        ),
        sa.ForeignKeyConstraint(["analysis_run_id"], ["analysis_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["transaction_id"], ["bank_transactions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_transaction_classifications"),
        sa.UniqueConstraint(
            "analysis_run_id",
            "transaction_id",
            name="uq_txn_classifications_run_txn",
        ),
    )
    op.create_index(
        "ix_txn_classifications_analysis_run_id",
        "transaction_classifications",
        ["analysis_run_id"],
    )
    op.create_index(
        "ix_txn_classifications_transaction_id",
        "transaction_classifications",
        ["transaction_id"],
    )

    # 10. analysis_metrics (M08)
    op.create_table(
        "analysis_metrics",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("analysis_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("metric_key", sa.String(length=80), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=True),
        sa.Column("value", sa.Numeric(20, 6), nullable=True),
        sa.Column("unit", sa.String(length=10), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.CheckConstraint(
            "unit IN ('INR', 'RATIO', 'COUNT', 'MONTHS', 'DAYS')",
            name="ck_analysis_metrics_unit",
        ),
        sa.ForeignKeyConstraint(["analysis_run_id"], ["analysis_runs.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_analysis_metrics"),
    )
    op.create_index("ix_analysis_metrics_analysis_run_id", "analysis_metrics", ["analysis_run_id"])
    op.execute(
        "CREATE UNIQUE INDEX uq_analysis_metrics_run_key_period "
        "ON analysis_metrics (analysis_run_id, metric_key, COALESCE(period, ''))"
    )

    # 11. findings (M09/M10)
    op.create_table(
        "findings",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("analysis_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code", sa.String(length=80), nullable=False),
        sa.Column("category", sa.String(length=40), nullable=False),
        sa.Column("severity", sa.String(length=10), nullable=False),
        sa.Column("source", sa.String(length=10), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("citations", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "values",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("policy_rule_id", sa.String(length=80), nullable=True),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "category IN ('DECLARED_VS_PROVEN', 'CROSS_DOCUMENT', 'BANKING_BEHAVIOUR', "
            "'IDENTITY', 'COMPLETENESS', 'POLICY_LIMIT', 'QUALITATIVE', 'SYSTEM')",
            name="ck_findings_category",
        ),
        sa.CheckConstraint(
            "severity IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')",
            name="ck_findings_severity",
        ),
        sa.CheckConstraint("source IN ('RULE', 'AI', 'SYSTEM')", name="ck_findings_source"),
        sa.ForeignKeyConstraint(["analysis_run_id"], ["analysis_runs.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_findings"),
    )
    op.create_index("ix_findings_analysis_run_id", "findings", ["analysis_run_id"])

    # 12. decisions (M13)
    op.create_table(
        "decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("application_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("analysis_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("decision", sa.String(length=10), nullable=False),
        sa.Column("comments", sa.Text(), nullable=True),
        sa.Column("reviewer_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resulting_status", sa.String(length=30), nullable=False),
        sa.CheckConstraint("decision IN ('APPROVED', 'REJECTED')", name="ck_decisions_decision"),
        sa.CheckConstraint(
            "resulting_status IN ('REFERRED_FOR_SANCTION', 'REJECTED')",
            name="ck_decisions_resulting_status",
        ),
        sa.ForeignKeyConstraint(["analysis_run_id"], ["analysis_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["application_id"], ["loan_applications.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["reviewer_id"], ["reviewers.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_decisions"),
        sa.UniqueConstraint("analysis_run_id", name="uq_decisions_analysis_run_id"),
    )
    op.create_index("ix_decisions_application_id", "decisions", ["application_id"])
    op.create_index("ix_decisions_reviewer_id", "decisions", ["reviewer_id"])

    # 13. credit_memos (M13)
    op.create_table(
        "credit_memos",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("application_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("analysis_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("decision_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_markdown", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=20), nullable=True),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["analysis_run_id"], ["analysis_runs.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["application_id"], ["loan_applications.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["decision_id"], ["decisions.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_credit_memos"),
        sa.UniqueConstraint("analysis_run_id", "version", name="uq_credit_memos_run_version"),
    )
    op.create_index("ix_credit_memos_application_id", "credit_memos", ["application_id"])
    op.create_index("ix_credit_memos_analysis_run_id", "credit_memos", ["analysis_run_id"])
    op.create_index("ix_credit_memos_decision_id", "credit_memos", ["decision_id"])


def downgrade() -> None:
    """Drop all 13 Phase-1 tables in reverse dependency order."""
    op.drop_index("ix_credit_memos_decision_id", table_name="credit_memos")
    op.drop_index("ix_credit_memos_analysis_run_id", table_name="credit_memos")
    op.drop_index("ix_credit_memos_application_id", table_name="credit_memos")
    op.drop_table("credit_memos")

    op.drop_index("ix_decisions_reviewer_id", table_name="decisions")
    op.drop_index("ix_decisions_application_id", table_name="decisions")
    op.drop_table("decisions")

    op.drop_index("ix_findings_analysis_run_id", table_name="findings")
    op.drop_table("findings")

    op.execute("DROP INDEX IF EXISTS uq_analysis_metrics_run_key_period")
    op.drop_index("ix_analysis_metrics_analysis_run_id", table_name="analysis_metrics")
    op.drop_table("analysis_metrics")

    op.drop_index(
        "ix_txn_classifications_transaction_id", table_name="transaction_classifications"
    )
    op.drop_index(
        "ix_txn_classifications_analysis_run_id", table_name="transaction_classifications"
    )
    op.drop_table("transaction_classifications")

    op.drop_index("uq_analysis_runs_one_active", table_name="analysis_runs")
    op.drop_index("ix_analysis_runs_policy_profile_id", table_name="analysis_runs")
    op.drop_index("ix_analysis_runs_submission_id", table_name="analysis_runs")
    op.drop_index("ix_analysis_runs_application_id", table_name="analysis_runs")
    op.drop_table("analysis_runs")

    op.drop_index("ix_bank_transactions_counterparty_key", table_name="bank_transactions")
    op.drop_index("ix_bank_transactions_sub_txn_date", table_name="bank_transactions")
    op.drop_index("ix_bank_transactions_submission_id", table_name="bank_transactions")
    op.drop_index("ix_bank_transactions_document_id", table_name="bank_transactions")
    op.drop_table("bank_transactions")

    op.drop_index("ix_submission_pages_document_id", table_name="submission_pages")
    op.drop_index("ix_submission_pages_file_id", table_name="submission_pages")
    op.drop_index("ix_submission_pages_submission_id", table_name="submission_pages")
    op.drop_table("submission_pages")

    op.drop_index("ix_documents_file_id", table_name="documents")
    op.drop_index("ix_documents_submission_id", table_name="documents")
    op.drop_table("documents")

    op.drop_index("ix_submission_files_carried_from_file_id", table_name="submission_files")
    op.drop_index("ix_submission_files_submission_id", table_name="submission_files")
    op.drop_table("submission_files")

    op.drop_index("ix_submissions_uploaded_by", table_name="submissions")
    op.drop_index("ix_submissions_carried_forward_from", table_name="submissions")
    op.drop_index("ix_submissions_application_id", table_name="submissions")
    op.drop_table("submissions")

    op.drop_index("ix_loan_applications_created_by", table_name="loan_applications")
    op.drop_index("ix_loan_applications_status_created_at", table_name="loan_applications")
    op.drop_table("loan_applications")

    op.drop_index("uq_policy_profiles_one_active", table_name="policy_profiles")
    op.drop_index("ix_policy_profiles_profile_key", table_name="policy_profiles")
    op.drop_table("policy_profiles")
