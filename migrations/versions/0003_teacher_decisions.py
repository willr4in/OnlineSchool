"""История ручных решений по отчёту."""

import sqlalchemy as sa
from alembic import op

revision = "0003_teacher_decisions"
down_revision = "0002_job_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "teacher_decisions",
        sa.Column("decision_id", sa.Text, primary_key=True),
        sa.Column("report_id", sa.Text, sa.ForeignKey("analysis_reports.report_id"), nullable=False),
        sa.Column("teacher_id", sa.Text, nullable=False),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("rationale", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('no_issue', 'needs_clarification', 'policy_violation')", name="ck_teacher_decisions_outcome",
        ),
        sa.CheckConstraint(
            "outcome <> 'policy_violation' OR rationale ~ '[^[:space:]]'", name="ck_teacher_decisions_rationale",
        ),
    )
    op.create_index("ix_teacher_decisions_report", "teacher_decisions", ["report_id", "created_at"])


def downgrade() -> None:
    op.drop_table("teacher_decisions")
