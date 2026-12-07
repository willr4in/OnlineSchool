"""Сдачи, задания анализа и отчёты."""

import sqlalchemy as sa
from alembic import op

revision = "0001_analysis_state"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "submissions",
        sa.Column("submission_id", sa.Text, primary_key=True),
        sa.Column("submission_hash", sa.Text, nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
    )
    op.create_table(
        "analysis_jobs",
        sa.Column("job_id", sa.Text, primary_key=True),
        sa.Column("submission_id", sa.Text, sa.ForeignKey("submissions.submission_id"), nullable=False),
        sa.Column("submission_hash", sa.Text, nullable=False),
        sa.Column("analyzer_id", sa.Text, nullable=False),
        sa.Column("config_hash", sa.Text, nullable=False),
        sa.Column("context", sa.JSON, nullable=False),
        sa.Column("idempotency_scope", sa.Text, nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("timeout_seconds", sa.Float, nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.Text),
        sa.UniqueConstraint("idempotency_scope", "idempotency_key", name="uq_analysis_jobs_idempotency"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled')",
            name="ck_analysis_jobs_status",
        ),
    )
    op.create_index("ix_analysis_jobs_submission", "analysis_jobs", ["submission_id"])
    op.create_index("ix_analysis_jobs_pending", "analysis_jobs", ["status", "queued_at"])
    op.create_table(
        "analysis_reports",
        sa.Column("report_id", sa.Text, primary_key=True),
        sa.Column("job_id", sa.Text, sa.ForeignKey("analysis_jobs.job_id"), nullable=False, unique=True),
        sa.Column("payload", sa.JSON, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("analysis_reports")
    op.drop_table("analysis_jobs")
    op.drop_table("submissions")
