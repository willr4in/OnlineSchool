"""Хранение сдач, заданий и отчётов в PostgreSQL."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from school_lab.domain.analysis import AnalysisContext, utc_now
from school_lab.domain.errors import SubmissionError
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob
from school_lab.domain.models import AnalysisReport, Submission
from school_lab.domain.validation import parse_assignment, parse_submission
from school_lab.services.persistent_jobs import PendingAnalysis

metadata = MetaData()
submissions = Table(
    "submissions", metadata,
    Column("submission_id", Text, primary_key=True),
    Column("submission_hash", Text, nullable=False),
    Column("payload", JSON, nullable=False),
)
jobs = Table(
    "analysis_jobs", metadata,
    Column("job_id", Text, primary_key=True),
    Column("submission_id", ForeignKey("submissions.submission_id"), nullable=False),
    Column("submission_hash", Text, nullable=False),
    Column("analyzer_id", Text, nullable=False),
    Column("config_hash", Text, nullable=False),
    Column("context", JSON, nullable=False),
    Column("idempotency_scope", Text, nullable=False),
    Column("idempotency_key", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("attempt_no", Integer, nullable=False),
    Column("timeout_seconds", Float, nullable=False),
    Column("queued_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("error", Text),
    UniqueConstraint("idempotency_scope", "idempotency_key", name="uq_analysis_jobs_idempotency"),
    CheckConstraint(
        "status IN ('pending', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled')",
        name="ck_analysis_jobs_status",
    ),
)
Index("ix_analysis_jobs_submission", jobs.c.submission_id)
Index("ix_analysis_jobs_pending", jobs.c.status, jobs.c.queued_at)
reports = Table(
    "analysis_reports", metadata,
    Column("report_id", Text, primary_key=True),
    Column("job_id", ForeignKey("analysis_jobs.job_id"), nullable=False, unique=True),
    Column("payload", JSON, nullable=False),
)


def _job(row: RowMapping) -> AnalysisJob:
    return AnalysisJob(
        job_id=row["job_id"], submission_id=row["submission_id"], submission_hash=row["submission_hash"],
        analyzer_id=row["analyzer_id"], config_hash=row["config_hash"], status=row["status"],
        attempt_no=row["attempt_no"], timeout_seconds=row["timeout_seconds"],
        queued_at=row["queued_at"].isoformat(),
        started_at=row["started_at"].isoformat() if row["started_at"] is not None else None,
        finished_at=row["finished_at"].isoformat() if row["finished_at"] is not None else None,
        error=row["error"],
    )


def _pending(row: RowMapping) -> PendingAnalysis:
    payload = row["context"]
    mode = payload["mode"]
    if mode not in ("baseline", "stub"):
        raise ValueError("В базе сохранён неизвестный режим анализа")
    return PendingAnalysis(
        _job(row),
        parse_submission(row["submission_payload"]),
        AnalysisContext(parse_assignment(payload["assignment"]), mode=mode, config_version=payload["config_version"]),
    )


class PostgresStorage:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self._sessions = async_sessionmaker(engine)

    @asynccontextmanager
    async def executor_lock(self) -> AsyncIterator[None]:
        """Один исполнитель на схему, чтобы восстановление не прерывало чужие задачи."""
        key = func.hashtext(func.current_schema())
        namespace = 327_908
        async with self.engine.connect() as connection:
            acquired = await connection.scalar(select(func.pg_try_advisory_lock(namespace, key)))
            await connection.commit()
            if not acquired:
                raise RuntimeError("Для этой схемы уже запущен исполнитель")
            try:
                yield
            finally:
                await connection.execute(select(func.pg_advisory_unlock(namespace, key)))
                await connection.commit()

    async def close(self) -> None:
        await self.engine.dispose()

    async def accept_submission(self, submission: Submission) -> tuple[bool, str]:
        digest = submission_hash(submission)
        statement = (
            pg_insert(submissions)
            .values(submission_id=submission.submission_id, submission_hash=digest, payload=asdict(submission))
            .on_conflict_do_nothing(index_elements=[submissions.c.submission_id])
            .returning(submissions.c.submission_id)
        )
        async with self._sessions.begin() as session:
            result = await session.execute(statement)
            if result.scalar_one_or_none() is not None:
                return True, digest
            result = await session.execute(
                select(submissions.c.submission_hash).where(submissions.c.submission_id == submission.submission_id)
            )
            if result.scalar_one() != digest:
                raise SubmissionError("conflict", "submission_id", "Идентификатор занят другой версией сдачи")
        return False, digest

    async def get_submission(self, submission_id: str) -> Submission | None:
        async with self._sessions() as session:
            result = await session.execute(
                select(submissions.c.payload).where(submissions.c.submission_id == submission_id)
            )
            payload = result.scalar_one_or_none()
        return parse_submission(payload) if payload is not None else None

    async def get_job(self, job_id: str) -> AnalysisJob | None:
        async with self._sessions() as session:
            result = await session.execute(select(jobs).where(jobs.c.job_id == job_id))
            row = result.mappings().one_or_none()
        return _job(row) if row is not None else None

    async def find_idempotent(self, scope: str, key: str) -> AnalysisJob | None:
        async with self._sessions() as session:
            result = await session.execute(
                select(jobs).where(jobs.c.idempotency_scope == scope, jobs.c.idempotency_key == key)
            )
            row = result.mappings().one_or_none()
        return _job(row) if row is not None else None

    async def add_job(self, job: AnalysisJob, context: AnalysisContext, scope: str, key: str) -> AnalysisJob:
        async with self._sessions.begin() as session:
            result = await session.execute(select(func.max(jobs.c.attempt_no)).where(
                jobs.c.submission_id == job.submission_id,
                jobs.c.analyzer_id == job.analyzer_id,
                jobs.c.config_hash == job.config_hash,
            ))
            job = replace(job, attempt_no=(result.scalar_one() or 0) + 1)
            await session.execute(insert(jobs).values(
                **{**asdict(job), "queued_at": datetime.fromisoformat(job.queued_at)},
                context=context.config_payload(), idempotency_scope=scope, idempotency_key=key,
            ))
        return job

    async def save_transition(self, job: AnalysisJob, report: AnalysisReport | None) -> None:
        if (job.status == "succeeded") != (report is not None):
            raise ValueError("Для успешного задания требуется отчёт")
        source = ("pending",) if job.status == "running" else ("pending", "running")
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(jobs)
                .where(jobs.c.job_id == job.job_id, jobs.c.status.in_(source))
                .values(
                    status=job.status,
                    started_at=datetime.fromisoformat(job.started_at) if job.started_at is not None else None,
                    finished_at=datetime.fromisoformat(job.finished_at) if job.finished_at is not None else None,
                    error=job.error,
                )
                .returning(jobs.c.job_id)
            )
            if result.scalar_one_or_none() is not None and report is not None:
                await session.execute(insert(reports).values(
                    job_id=job.job_id, report_id=report.report_id, payload=asdict(report),
                ))

    async def cancel_job(self, job_id: str) -> AnalysisJob | None:
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(jobs).where(jobs.c.job_id == job_id, jobs.c.status.in_(("pending", "running")))
                .values(status="cancelled", finished_at=utc_now(), error=None)
                .returning(*jobs.c)
            )
            row = result.mappings().one_or_none()
            if row is None:
                result = await session.execute(select(jobs).where(jobs.c.job_id == job_id))
                row = result.mappings().one_or_none()
        return _job(row) if row is not None else None

    async def list_reports(self, submission_id: str) -> list[dict[str, object]]:
        async with self._sessions() as session:
            result = await session.execute(
                select(reports.c.payload).join(jobs, reports.c.job_id == jobs.c.job_id)
                .where(jobs.c.submission_id == submission_id, jobs.c.status == "succeeded")
                .order_by(jobs.c.finished_at, reports.c.report_id)
            )
            return [dict(payload) for payload in result.scalars()]

    async def recover(self) -> list[PendingAnalysis]:
        async with self._sessions.begin() as session:
            await session.execute(
                update(jobs).where(jobs.c.status == "running")
                .values(status="failed", finished_at=utc_now(), error="Анализ прерван перезапуском приложения")
            )
            result = await session.execute(
                select(jobs, submissions.c.payload.label("submission_payload"))
                .join(submissions, jobs.c.submission_id == submissions.c.submission_id)
                .where(jobs.c.status == "pending")
                .order_by(jobs.c.queued_at, jobs.c.job_id)
            )
            return [_pending(row) for row in result.mappings()]
