"""Allow APPLICATION_UPDATED audit events (declared figures changed via PATCH) (P1-04 review).

Revision ID: 20261202_0900
Revises: 20261201_2255
Create Date: 2026-12-02 09:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261202_0900"
down_revision: str | Sequence[str] | None = "20261201_2255"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BASE = (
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


def _set_allowed(types: tuple[str, ...]) -> None:
    # A CHECK constraint is metadata, not row data: replacing it never touches ledger rows,
    # so the append-only trigger is unaffected.
    op.drop_constraint("ck_audit_events_event_type", "audit_events", type_="check")
    values = ", ".join(f"'{t}'" for t in types)
    op.create_check_constraint(
        "ck_audit_events_event_type", "audit_events", f"event_type IN ({values})"
    )


def upgrade() -> None:
    _set_allowed((*_BASE, "APPLICATION_UPDATED"))


def downgrade() -> None:
    # Fails (by design) if APPLICATION_UPDATED events already exist: ledger rows are never
    # deleted (R-19), so the downgrade cannot silently drop history.
    _set_allowed(_BASE)
