"""Add reviewers table for per-reviewer API keys and roles (M02, P0-03).

Revision ID: 20261201_1845
Revises: 20261201_1835
Create Date: 2026-12-01 18:45:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261201_1845"
down_revision: str | Sequence[str] | None = "20261201_1835"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the reviewers table (DATA_MODEL §2.1)."""
    op.create_table(
        "reviewers",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("api_key_prefix", sa.String(length=12), nullable=False),
        sa.Column("api_key_hash", sa.String(length=64), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_reviewers"),
        # Name is relied on by reviewer_service.create_reviewer to tell an email clash
        # apart from a (practically impossible) key-prefix clash. Postgres UNIQUE allows
        # many NULLs, which gives "unique when not null" semantics.
        sa.UniqueConstraint("email", name="uq_reviewers_email"),
        sa.UniqueConstraint("api_key_prefix", name="uq_reviewers_api_key_prefix"),
        sa.CheckConstraint(
            "role IN ('ADMIN', 'UNDERWRITER', 'INTAKE')",
            name="ck_reviewers_role",
        ),
    )
    op.create_index("ix_reviewers_role_active", "reviewers", ["role", "is_active"])


def downgrade() -> None:
    """Drop the reviewers table."""
    op.drop_index("ix_reviewers_role_active", table_name="reviewers")
    op.drop_table("reviewers")
