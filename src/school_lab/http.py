"""FastAPI для приёма сдач и управления заданиями анализа."""

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import create_async_engine

from school_lab.adapters.api import STRICT, SubmissionIn
from school_lab.adapters.http_auth import Principal, load_principals
from school_lab.adapters.postgres import PostgresStorage
from school_lab.adapters.process_analysis import run_in_process
from school_lab.adapters.sources import load_assignments
from school_lab.app import build_registry
from school_lab.domain.errors import AnalysisFailure, SubmissionError
from school_lab.domain.jobs import AnalysisJob
from school_lab.domain.models import Assignment, Submission
from school_lab.services.jobs import AnalysisRunner, JobQueueFull
from school_lab.services.persistent_jobs import IdempotencyConflict, PersistentAnalysisService


class AnalysisIn(BaseModel):
    model_config = STRICT
    analyzer_id: str = Field(default="length", min_length=1, max_length=128)


def build_http_app(
    store: PostgresStorage,
    assignments: Mapping[str, Assignment],
    principals: Mapping[str, Principal],
    *,
    runner: AnalysisRunner = run_in_process,
    concurrency_limit: int = 3,
    queue_limit: int = 20,
    timeout_seconds: float = 10.0,
) -> FastAPI:
    service = PersistentAnalysisService(
        store, assignments, build_registry(), runner, concurrency_limit=concurrency_limit,
        queue_limit=queue_limit, timeout_seconds=timeout_seconds,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            async with store.executor_lock():
                try:
                    await service.recover()
                    yield
                finally:
                    await service.close()
        finally:
            await store.close()

    app = FastAPI(title="OnlineSchool", lifespan=lifespan)
    bearer = HTTPBearer(auto_error=False)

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

    @app.get("/submissions/{submission_id}/reports")
    async def get_reports(
        submission_id: str, principal: Annotated[Principal, Depends(current_principal)],
    ) -> list[dict[str, object]]:
        await visible_submission(submission_id, principal)
        return await store.list_reports(submission_id)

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
    principals = load_principals(Path(os.environ["SCHOOL_LAB_AUTH_FILE"]))
    store = PostgresStorage(create_async_engine(os.environ["SCHOOL_LAB_DATABASE_URL"], hide_parameters=True))
    return build_http_app(
        store, assignments, principals,
        concurrency_limit=int(os.environ.get("SCHOOL_LAB_CONCURRENCY_LIMIT", "3")),
        queue_limit=int(os.environ.get("SCHOOL_LAB_QUEUE_LIMIT", "20")),
        timeout_seconds=float(os.environ.get("SCHOOL_LAB_TIMEOUT_SECONDS", "10")),
    )
