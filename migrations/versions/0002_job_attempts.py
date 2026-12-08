"""История попыток и настройки повторов."""

import sqlalchemy as sa
from alembic import op

revision = "0002_job_attempts"
down_revision = "0001_analysis_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("analysis_jobs", sa.Column("correlation_id", sa.Text))
    op.add_column("analysis_jobs", sa.Column("max_attempts", sa.Integer, nullable=False, server_default="3"))
    op.add_column("analysis_jobs", sa.Column("retry_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE analysis_jobs SET correlation_id = job_id")
    op.alter_column("analysis_jobs", "correlation_id", nullable=False)
    op.create_table(
        "job_attempts",
        sa.Column("job_id", sa.Text, sa.ForeignKey("analysis_jobs.job_id"), primary_key=True),
        sa.Column("attempt_no", sa.Integer, primary_key=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.Text),
        sa.Column("analyzer_version", sa.Text),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted')",
            name="ck_job_attempts_status",
        ),
    )
    op.execute("""
        INSERT INTO job_attempts (job_id, attempt_no, status, started_at, finished_at, analyzer_version)
        SELECT j.job_id, 1, j.status, j.started_at, j.finished_at, r.payload ->> 'analyzer_version'
        FROM analysis_jobs AS j
        LEFT JOIN analysis_reports AS r ON r.job_id = j.job_id
        WHERE j.started_at IS NOT NULL AND j.status <> 'pending'
    """)


def downgrade() -> None:
    op.drop_table("job_attempts")
    op.drop_column("analysis_jobs", "retry_at")
    op.drop_column("analysis_jobs", "max_attempts")
    op.drop_column("analysis_jobs", "correlation_id")
