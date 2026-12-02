"""Add audit_events table and append-only hash-chain triggers (M14, P0-02).

Revision ID: 20261201_1835
Revises: 20261201_1820
Create Date: 2026-12-01 18:35:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261201_1835"
down_revision: str | Sequence[str] | None = "20261201_1820"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_EVENT_TYPES = (
    "APPLICATION_CREATED",
    "SUBMISSION_RECEIVED",
    "SUBMISSION_PROCESSED",
    "SUBMISSION_FAILED",
    "SUBMISSION_SUPERSEDED",
    "ANALYSIS_STARTED",
    "ANALYSIS_COMPLETED",
    "ANALYSIS_FAILED",
    "ANALYSIS_SUPERSEDED",
    "DECISION_RECORDED",
    "REVIEWER_CREATED",
    "REVIEWER_DEACTIVATED",
    "API_KEY_ROTATED",
    "POLICY_PROFILE_LOADED",
)


def upgrade() -> None:
    """Create audit_events table, hash-chain insert trigger, and immutability trigger."""
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    event_types_sql = ", ".join(f"'{t}'" for t in _EVENT_TYPES)
    op.create_table(
        "audit_events",
        sa.Column("seq", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("application_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("analysis_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_type", sa.String(length=10), nullable=False),
        sa.Column("actor_id", sa.String(length=100), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("self_hash", sa.String(length=64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "actor_type IN ('REVIEWER', 'SYSTEM')",
            name="ck_audit_events_actor_type",
        ),
        sa.CheckConstraint(
            f"event_type IN ({event_types_sql})",
            name="ck_audit_events_event_type",
        ),
        sa.PrimaryKeyConstraint("seq"),
        sa.UniqueConstraint("event_id", name="uq_audit_events_event_id"),
    )
    op.create_index(
        "ix_audit_events_application_id",
        "audit_events",
        ["application_id"],
        unique=False,
    )
    op.create_index(
        "ix_audit_events_analysis_run_id",
        "audit_events",
        ["analysis_run_id"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit_events_before_insert()
        RETURNS trigger AS $$
        DECLARE
            last_seq  BIGINT;
            last_hash TEXT;
        BEGIN
            PERFORM pg_advisory_xact_lock(720100100);

            SELECT seq, self_hash INTO last_seq, last_hash
            FROM audit_events
            ORDER BY seq DESC
            LIMIT 1;

            NEW.seq       := COALESCE(last_seq, 0) + 1;
            NEW.prev_hash := COALESCE(last_hash, repeat('0', 64));
            NEW.self_hash := encode(digest(concat_ws('|',
                NEW.seq::text,
                NEW.event_id::text,
                NEW.event_type,
                COALESCE(NEW.application_id::text, ''),
                COALESCE(NEW.analysis_run_id::text, ''),
                NEW.actor_type,
                NEW.actor_id,
                to_char(NEW.occurred_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                NEW.payload_hash,
                NEW.prev_hash
            ), 'sha256'), 'hex');

            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_hash
        BEFORE INSERT ON audit_events
        FOR EACH ROW EXECUTE FUNCTION audit_events_before_insert()
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION audit_events_block_change()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_no_update
        BEFORE UPDATE OR DELETE ON audit_events
        FOR EACH ROW EXECUTE FUNCTION audit_events_block_change()
        """
    )


def downgrade() -> None:
    """Drop audit_events triggers, functions, indexes, and table."""
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_update ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_block_change()")
    op.execute("DROP TRIGGER IF EXISTS audit_events_hash ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_before_insert()")
    op.drop_index("ix_audit_events_analysis_run_id", table_name="audit_events")
    op.drop_index("ix_audit_events_application_id", table_name="audit_events")
    op.drop_table("audit_events")
