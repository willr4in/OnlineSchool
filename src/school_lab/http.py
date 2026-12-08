"""FastAPI для приёма сдач и управления заданиями анализа."""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from school_lab.adapters.api import STRICT, SubmissionIn
from school_lab.adapters.http_auth import Principal, configured_principals
from school_lab.adapters.postgres import ExecutorBusy, PostgresStorage, is_temporary_database_error
from school_lab.adapters.process_analysis import run_in_process
from school_lab.adapters.settings import database_url
from school_lab.adapters.sources import load_assignments
from school_lab.app import build_registry
from school_lab.domain.analysis import utc_now
from school_lab.domain.decisions import DecisionOutcome, TeacherDecision
from school_lab.domain.errors import AnalysisFailure, StorageUnavailable, SubmissionError
from school_lab.domain.jobs import AnalysisJob, JobAttempt
from school_lab.domain.models import Assignment, Submission
from school_lab.services.jobs import AnalysisRunner, JobQueueFull
from school_lab.services.persistent_jobs import IdempotencyConflict, PersistentAnalysisService
from school_lab.services.reliability import RetryPolicy

CHECKED_RUNNER: AnalysisRunner = partial(run_in_process, check_syntax=True)


class AnalysisIn(BaseModel):
    model_config = STRICT
    analyzer_id: str = Field(default="length", min_length=1, max_length=128)


class DecisionIn(BaseModel):
    model_config = STRICT
    outcome: DecisionOutcome
    rationale: str = ""


class DecisionOut(BaseModel):
    decision_id: str
    report_id: str
    outcome: DecisionOutcome
    rationale: str
    created_at: str
    teacher_id: str | None = None

    @classmethod
    def from_decision(cls, decision: TeacherDecision, *, include_teacher: bool) -> "DecisionOut":
        return cls(
            decision_id=decision.decision_id, report_id=decision.report_id, outcome=decision.outcome,
            rationale=decision.rationale, created_at=decision.created_at,
            teacher_id=decision.teacher_id if include_teacher else None,
        )


def build_http_app(
    store: PostgresStorage,
    assignments: Mapping[str, Assignment],
    principals: Mapping[str, Principal],
    *,
    runner: AnalysisRunner = CHECKED_RUNNER,
    concurrency_limit: int = 3,
    queue_limit: int = 20,
    timeout_seconds: float = 10.0,
    retry_policy: RetryPolicy | None = None,
    retry_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> FastAPI:
    service = PersistentAnalysisService(
        store, assignments, build_registry(), runner, concurrency_limit=concurrency_limit,
        queue_limit=queue_limit, timeout_seconds=timeout_seconds,
        retry_policy=retry_policy or RetryPolicy(), retry_sleep=retry_sleep,
    )
    initialized = asyncio.Event()

    async def initialize(stack: AsyncExitStack) -> None:
        async with AsyncExitStack() as lease:
            async with asyncio.timeout(2):
                await lease.enter_async_context(store.executor_lock())
            await service.recover()
            stack.push_async_callback(lease.pop_all().aclose)
            initialized.set()

    async def retry_startup(stack: AsyncExitStack) -> None:
        while not initialized.is_set():
            await asyncio.sleep(1)
            try:
                await initialize(stack)
            except (SQLAlchemyError, OSError, TimeoutError, ExecutorBusy):
                continue

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            async with AsyncExitStack() as stack:
                startup = None
                try:
                    try:
                        await initialize(stack)
                    except (SQLAlchemyError, OSError, TimeoutError, ExecutorBusy):
                        startup = asyncio.create_task(retry_startup(stack))
                    yield
                finally:
                    initialized.clear()
                    if startup is not None:
                        startup.cancel()
                        await asyncio.gather(startup, return_exceptions=True)
                    await service.close()
        finally:
            await store.close()

    app = FastAPI(title="OnlineSchool", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

    @app.get("/live")
    async def live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/ready")
    async def ready() -> JSONResponse:
        if initialized.is_set() and not service.recovery_required:
            try:
                async with asyncio.timeout(1):
                    await store.ping()
            except (SQLAlchemyError, OSError, TimeoutError):
                pass
            else:
                return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "unready"}, status_code=503)

    @app.exception_handler(DBAPIError)
    @app.exception_handler(OSError)
    @app.exception_handler(StorageUnavailable)
    async def unavailable(_: Request, exc: Exception) -> JSONResponse:
        if not is_temporary_database_error(exc):
            raise exc
        return JSONResponse({"detail": "Хранилище временно недоступно"}, status_code=503)

    def current_principal(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Principal:
        principal = principals.get(credentials.credentials) if credentials is not None else None
        if principal is None:
            raise HTTPException(401, "Требуется действующий токен", headers={"WWW-Authenticate": "Bearer"})
        return principal

    def not_found() -> HTTPException:
        return HTTPException(404, "Объект не найден")

    async def visible_submission(submission_id: str, principal: Principal) -> Submission:
        submission = await store.get_submission(submission_id)
        if submission is None or not principal.can_view(submission):
            raise not_found()
        return submission

    async def visible_job(job_id: str, principal: Principal) -> AnalysisJob:
        job = await store.get_job(job_id)
        if job is None:
            raise not_found()
        await visible_submission(job.submission_id, principal)
        return job

    async def check_report_access(report_id: str, principal: Principal) -> None:
        submission = await store.get_report_submission(report_id)
        if submission is None or not principal.can_view(submission):
            raise not_found()

    @app.post("/submissions", status_code=201, responses={200: {"description": "Сдача уже принята"}})
    async def post_submission(
        body: SubmissionIn, response: Response, principal: Annotated[Principal, Depends(current_principal)],
    ) -> dict[str, str]:
        submission = body.to_domain()
        if principal.role != "student" or not principal.can_view(submission):
            raise HTTPException(403, "Можно отправить только свою сдачу")
        if submission.assignment_id not in assignments:
            raise HTTPException(422, "Неизвестное задание")
        try:
            created, digest = await store.accept_submission(submission)
        except SubmissionError as exc:
            await visible_submission(submission.submission_id, principal)
            raise HTTPException(409, exc.message) from exc
        if not created:
            response.status_code = 200
        return {
            "status": "accepted" if created else "duplicate",
            "submission_id": submission.submission_id,
            "content_hash": digest,
        }

    @app.post("/submissions/{submission_id}/analysis", status_code=202)
    async def post_analysis(
        submission_id: str,
        body: AnalysisIn,
        key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
        principal: Annotated[Principal, Depends(current_principal)],
    ) -> AnalysisJob:
        if not initialized.is_set() or service.recovery_required:
            raise HTTPException(503, "Исполнитель пока не готов принимать задания")
        submission = await visible_submission(submission_id, principal)
        if not key.strip():
            raise HTTPException(422, "Ключ идемпотентности должен быть непустым")
        try:
            return await service.submit(submission, body.analyzer_id, principal.idempotency_scope, key)
        except IdempotencyConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except JobQueueFull as exc:
            raise HTTPException(503, str(exc)) from exc
        except AnalysisFailure as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/jobs/{job_id}")
    async def get_job(job_id: str, principal: Annotated[Principal, Depends(current_principal)]) -> AnalysisJob:
        return await visible_job(job_id, principal)

    @app.get("/jobs/{job_id}/attempts")
    async def get_attempts(
        job_id: str, principal: Annotated[Principal, Depends(current_principal)],
    ) -> list[JobAttempt]:
        await visible_job(job_id, principal)
        return await store.list_attempts(job_id)

    @app.get("/diagnostics")
    async def diagnostics(principal: Annotated[Principal, Depends(current_principal)]) -> dict[str, object]:
        if principal.role != "teacher":
            raise HTTPException(403, "Требуется роль преподавателя")
        return await store.summary(principal.subject)

    @app.get("/submissions/{submission_id}/reports")
    async def get_reports(
        submission_id: str, principal: Annotated[Principal, Depends(current_principal)],
    ) -> list[dict[str, object]]:
        await visible_submission(submission_id, principal)
        return await store.list_reports(submission_id)

    @app.get("/reports/{report_id}/decisions", response_model_exclude_none=True)
    async def get_decisions(
        report_id: str, principal: Annotated[Principal, Depends(current_principal)],
    ) -> list[DecisionOut]:
        await check_report_access(report_id, principal)
        return [
            DecisionOut.from_decision(decision, include_teacher=principal.role == "teacher")
            for decision in await store.list_decisions(report_id)
        ]

    @app.post("/reports/{report_id}/decisions", status_code=201)
    async def post_decision(
        report_id: str, body: DecisionIn, principal: Annotated[Principal, Depends(current_principal)],
    ) -> TeacherDecision:
        if principal.role != "teacher":
            raise HTTPException(403, "Требуется роль преподавателя")
        await check_report_access(report_id, principal)
        if principal.teacher_id is None:
            raise HTTPException(403, "Для решения задайте идентификатор преподавателя")
        try:
            decision = TeacherDecision(
                uuid4().hex, report_id, principal.teacher_id, body.outcome, body.rationale, utc_now().isoformat(),
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        await store.add_decision(decision)
        return decision

    @app.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, principal: Annotated[Principal, Depends(current_principal)]) -> AnalysisJob:
        await visible_job(job_id, principal)
        job = await service.cancel(job_id)
        if job is None:
            raise not_found()
        return job

    return app


def create_app() -> FastAPI:
    assignments = load_assignments(Path(os.environ.get("SCHOOL_LAB_ASSIGNMENTS", "data/assignments.json")))
    principals = configured_principals()
    store = PostgresStorage(create_async_engine(
        database_url(), hide_parameters=True, connect_args={"timeout": 2}, pool_timeout=2,
    ))
    return build_http_app(
        store, assignments, principals,
        concurrency_limit=int(os.environ.get("SCHOOL_LAB_CONCURRENCY_LIMIT", "3")),
        queue_limit=int(os.environ.get("SCHOOL_LAB_QUEUE_LIMIT", "20")),
        timeout_seconds=float(os.environ.get("SCHOOL_LAB_TIMEOUT_SECONDS", "10")),
        retry_policy=RetryPolicy(
            max_attempts=int(os.environ.get("SCHOOL_LAB_MAX_ATTEMPTS", "3")),
            base_delay=float(os.environ.get("SCHOOL_LAB_RETRY_BASE_SECONDS", "0.1")),
            max_delay=float(os.environ.get("SCHOOL_LAB_RETRY_MAX_SECONDS", "2")),
        ),
    )
