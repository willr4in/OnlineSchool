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
    case,
    func,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from school_lab.domain.analysis import AnalysisContext, utc_now
from school_lab.domain.decisions import TeacherDecision
from school_lab.domain.errors import StorageUnavailable, SubmissionError
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob, JobAttempt
from school_lab.domain.models import Submission
from school_lab.domain.validation import parse_assignment, parse_submission
from school_lab.services.persistent_jobs import PendingAnalysis
from school_lab.services.reliability import AttemptResult, log_attempt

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
    Column("correlation_id", Text, nullable=False),
    Column("max_attempts", Integer, nullable=False, server_default="3"),
    Column("retry_at", DateTime(timezone=True)),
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
decisions = Table(
    "teacher_decisions", metadata,
    Column("decision_id", Text, primary_key=True),
    Column("report_id", ForeignKey("analysis_reports.report_id"), nullable=False),
    Column("teacher_id", Text, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("rationale", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "outcome IN ('no_issue', 'needs_clarification', 'policy_violation')", name="ck_teacher_decisions_outcome",
    ),
    CheckConstraint(
        "outcome <> 'policy_violation' OR rationale ~ '[^[:space:]]'", name="ck_teacher_decisions_rationale",
    ),
)
Index("ix_teacher_decisions_report", decisions.c.report_id, decisions.c.created_at)
attempts = Table(
    "job_attempts", metadata,
    Column("job_id", ForeignKey("analysis_jobs.job_id"), primary_key=True),
    Column("attempt_no", Integer, primary_key=True),
    Column("status", Text, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("error_code", Text),
    Column("analyzer_version", Text),
    CheckConstraint(
        "status IN ('running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted')",
        name="ck_job_attempts_status",
    ),
)


def is_temporary_database_error(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, TimeoutError, StorageUnavailable)):
        return True
    if isinstance(exc, DBAPIError):
        state = getattr(exc.orig, "sqlstate", "") or ""
        return bool(
            exc.connection_invalidated or state.startswith("08")
            or state in {"40001", "40P01", "57014", "57P01", "57P02", "57P03", "53300"}
            or (not state and isinstance(exc, OperationalError))
        )
    return False


def _attempt(row: RowMapping) -> JobAttempt:
    return JobAttempt(
        job_id=row["job_id"], attempt_no=row["attempt_no"], status=row["status"],
        started_at=row["started_at"].isoformat(),
        finished_at=row["finished_at"].isoformat() if row["finished_at"] is not None else None,
        error_code=row["error_code"], analyzer_version=row["analyzer_version"],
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
        correlation_id=row["correlation_id"], max_attempts=row["max_attempts"],
        retry_at=row["retry_at"].isoformat() if row["retry_at"] is not None else None,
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


class ExecutorBusy(RuntimeError):
    """Исполнитель для этой схемы уже запущен."""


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
                raise ExecutorBusy("Для этой схемы уже запущен исполнитель")
            try:
                yield
            finally:
                await connection.execute(select(func.pg_advisory_unlock(namespace, key)))
                await connection.commit()

    async def close(self) -> None:
        await self.engine.dispose()

    async def ping(self) -> None:
        async with self._sessions() as session:
            await session.execute(select(1))

    @asynccontextmanager
    async def _attempt_transaction(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self._sessions.begin() as session:
                yield session
        except (DBAPIError, OSError, TimeoutError) as exc:
            if is_temporary_database_error(exc):
                raise StorageUnavailable("Временная ошибка PostgreSQL") from None
            raise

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
            job = replace(
                job, attempt_no=(result.scalar_one() or 0) + 1, correlation_id=job.correlation_id or job.job_id,
            )
            await session.execute(insert(jobs).values(
                **{**asdict(job), "queued_at": datetime.fromisoformat(job.queued_at)},
                context=context.config_payload(), idempotency_scope=scope, idempotency_key=key,
            ))
        return job

    async def begin_attempt(self, job_id: str, analyzer_version: str | None) -> JobAttempt | None:
        async with self._attempt_transaction() as session:
            status = (await session.execute(
                select(jobs.c.status).where(jobs.c.job_id == job_id).with_for_update()
            )).scalar_one_or_none()
            if status not in ("pending", "running"):
                return None
            latest = (await session.execute(
                select(attempts).where(attempts.c.job_id == job_id).order_by(attempts.c.attempt_no.desc()).limit(1)
            )).mappings().one_or_none()
            if status == "running":
                return _attempt(latest) if latest is not None and latest["status"] == "running" else None
            number = latest["attempt_no"] + 1 if latest is not None else 1
            now = utc_now()
            row = (await session.execute(insert(attempts).values(
                job_id=job_id, attempt_no=number, status="running", started_at=now,
                analyzer_version=analyzer_version,
            ).returning(*attempts.c))).mappings().one()
            await session.execute(update(jobs).where(jobs.c.job_id == job_id).values(
                status="running", started_at=func.coalesce(jobs.c.started_at, now), retry_at=None,
            ))
            return _attempt(row)

    async def finish_attempt(self, attempt: JobAttempt, result: AttemptResult) -> bool:
        report = result.report
        if (result.status == "succeeded") != (report is not None):
            raise ValueError("Для успешной попытки требуется отчёт")
        async with self._attempt_transaction() as session:
            status = (await session.execute(
                select(jobs.c.status).where(jobs.c.job_id == attempt.job_id).with_for_update()
            )).scalar_one_or_none()
            current = (await session.execute(select(attempts.c.status).where(
                attempts.c.job_id == attempt.job_id, attempts.c.attempt_no == attempt.attempt_no,
            ))).scalar_one_or_none()
            if current is None or status == "cancelled":
                return False
            if current != "running":
                return bool(current == result.status)
            if status != "running":
                return False
            now = utc_now()
            await session.execute(update(attempts).where(
                attempts.c.job_id == attempt.job_id, attempts.c.attempt_no == attempt.attempt_no,
            ).values(
                status=result.status, finished_at=now, error_code=result.error_code,
                analyzer_version=report.analyzer_version if report else attempt.analyzer_version,
            ))
            retrying = result.retry_at is not None
            await session.execute(update(jobs).where(jobs.c.job_id == attempt.job_id).values(
                status="pending" if retrying else result.status, error=result.error,
                finished_at=None if retrying else now,
                retry_at=datetime.fromisoformat(result.retry_at) if result.retry_at is not None else None,
            ))
            if report is not None:
                await session.execute(insert(reports).values(
                    job_id=attempt.job_id, report_id=report.report_id, payload=asdict(report),
                ))
            return True

    async def fail_pending(self, job_id: str, message: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(jobs).where(jobs.c.job_id == job_id, jobs.c.status == "pending")
                .values(status="failed", finished_at=utc_now(), retry_at=None, error=message)
            )

    async def cancel_job(self, job_id: str) -> AnalysisJob | None:
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(jobs).where(jobs.c.job_id == job_id, jobs.c.status.in_(("pending", "running")))
                .values(status="cancelled", finished_at=utc_now(), error=None, retry_at=None)
                .returning(*jobs.c)
            )
            row = result.mappings().one_or_none()
            if row is None:
                result = await session.execute(select(jobs).where(jobs.c.job_id == job_id))
                row = result.mappings().one_or_none()
            else:
                await session.execute(update(attempts).where(
                    attempts.c.job_id == job_id, attempts.c.status == "running",
                ).values(status="cancelled", finished_at=row["finished_at"]))
        return _job(row) if row is not None else None

    async def list_reports(self, submission_id: str) -> list[dict[str, object]]:
        async with self._sessions() as session:
            result = await session.execute(
                select(reports.c.payload).join(jobs, reports.c.job_id == jobs.c.job_id)
                .where(jobs.c.submission_id == submission_id, jobs.c.status == "succeeded")
                .order_by(jobs.c.finished_at, reports.c.report_id)
            )
            return [dict(payload) for payload in result.scalars()]

    async def get_report_submission(self, report_id: str) -> Submission | None:
        async with self._sessions() as session:
            result = await session.execute(
                select(submissions.c.payload).join(jobs, jobs.c.submission_id == submissions.c.submission_id)
                .join(reports, reports.c.job_id == jobs.c.job_id)
                .where(reports.c.report_id == report_id, jobs.c.status == "succeeded")
            )
            payload = result.scalar_one_or_none()
        return parse_submission(payload) if payload is not None else None

    async def add_decision(self, decision: TeacherDecision) -> None:
        values = {**asdict(decision), "created_at": datetime.fromisoformat(decision.created_at)}
        async with self._sessions.begin() as session:
            await session.execute(insert(decisions).values(**values))

    async def list_decisions(self, report_id: str) -> list[TeacherDecision]:
        async with self._sessions() as session:
            rows = (await session.execute(
                select(decisions).where(decisions.c.report_id == report_id)
                .order_by(decisions.c.created_at, decisions.c.decision_id)
            )).mappings()
            return [
                TeacherDecision(
                    row["decision_id"], row["report_id"], row["teacher_id"], row["outcome"],
                    row["rationale"], row["created_at"].isoformat(),
                )
                for row in rows
            ]

    async def recover(self) -> list[PendingAnalysis]:
        async with self._sessions.begin() as session:
            now = utc_now()
            interrupted = (await session.execute(update(attempts).where(
                attempts.c.status == "running",
            ).values(status="interrupted", finished_at=now, error_code="worker_interrupted")
                .returning(*attempts.c))).mappings().all()
            latest = select(func.max(attempts.c.attempt_no)).where(attempts.c.job_id == jobs.c.job_id).scalar_subquery()
            room = func.coalesce(latest, 0) < jobs.c.max_attempts
            changed = (await session.execute(update(jobs).where(jobs.c.status == "running").values(
                status=case((room, "pending"), else_="failed"),
                finished_at=case((room, None), else_=now),
                error="Анализ прерван перезапуском приложения",
            ).returning(*jobs.c))).mappings().all()
            result = await session.execute(
                select(jobs, submissions.c.payload.label("submission_payload"))
                .join(submissions, jobs.c.submission_id == submissions.c.submission_id)
                .where(jobs.c.status == "pending")
                .order_by(jobs.c.queued_at, jobs.c.job_id)
            )
            pending = [_pending(row) for row in result.mappings()]
        by_id = {row["job_id"]: _job(row) for row in changed}
        for row in interrupted:
            attempt = _attempt(row)
            log_attempt(by_id[attempt.job_id], attempt, status="interrupted",
                        duration_ms=(now - row["started_at"]).total_seconds() * 1000, error_code="worker_interrupted")
        return pending

    async def list_attempts(self, job_id: str) -> list[JobAttempt]:
        async with self._sessions() as session:
            rows = (await session.execute(select(attempts).where(
                attempts.c.job_id == job_id,
            ).order_by(attempts.c.attempt_no))).mappings()
            return [_attempt(row) for row in rows]

    async def summary(self, assignment_id: str) -> dict[str, object]:
        scoped = jobs.join(submissions, submissions.c.submission_id == jobs.c.submission_id)
        matches = submissions.c.payload["assignment_id"].as_string() == assignment_id
        async with self._sessions() as session:
            counts = await session.execute(select(jobs.c.status, func.count()).select_from(scoped)
                                           .where(matches).group_by(jobs.c.status))
            metrics = await session.execute(select(
                func.avg(func.extract("epoch", attempts.c.finished_at - attempts.c.started_at)) * 1000,
                func.count().filter(attempts.c.attempt_no > 1),
            ).select_from(scoped.join(attempts, attempts.c.job_id == jobs.c.job_id)).where(matches))
            duration, retries = metrics.one()
            return {
                "jobs_by_status": dict(counts.tuples().all()),
                "average_processing_ms": round(float(duration), 2) if duration is not None else None,
                "retries": retries,
            }
