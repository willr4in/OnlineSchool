"""Постановка заданий с сохранением состояния и восстановлением очереди."""

import asyncio
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol

from school_lab.domain.analysis import AnalysisContext, utc_now
from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob
from school_lab.domain.models import AnalysisReport, Assignment, Submission
from school_lab.services.analysis import AnalysisWork, AnalyzerRegistry
from school_lab.services.jobs import AnalysisJobService, AnalysisRunner


@dataclass(frozen=True, slots=True)
class PendingAnalysis:
    job: AnalysisJob
    submission: Submission
    context: AnalysisContext


class AnalysisStorage(Protocol):
    async def find_idempotent(self, scope: str, key: str) -> AnalysisJob | None: ...
    async def add_job(self, job: AnalysisJob, context: AnalysisContext, scope: str, key: str) -> AnalysisJob: ...
    async def save_transition(self, job: AnalysisJob, report: AnalysisReport | None) -> None: ...
    async def cancel_job(self, job_id: str) -> AnalysisJob | None: ...
    async def recover(self) -> list[PendingAnalysis]: ...


class IdempotencyConflict(Exception):
    """Ключ уже использован для другого запроса."""


async def _commit_even_if_disconnected[Result](operation: Coroutine[Any, Any, Result]) -> Result:
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class PersistentAnalysisService:
    def __init__(
        self,
        store: AnalysisStorage,
        assignments: Mapping[str, Assignment],
        registry: AnalyzerRegistry,
        runner: AnalysisRunner,
        *,
        concurrency_limit: int,
        queue_limit: int,
        timeout_seconds: float,
    ) -> None:
        self._store = store
        self._assignments = assignments
        self._registry = registry
        self._submit_lock = asyncio.Lock()
        self._executor = AnalysisJobService(
            None, runner, concurrency_limit=concurrency_limit, queue_limit=queue_limit,
            timeout_seconds=timeout_seconds, save_transition=store.save_transition,
        )

    async def submit(self, submission: Submission, analyzer_id: str, scope: str, key: str) -> AnalysisJob:
        assignment = self._assignments.get(submission.assignment_id)
        if assignment is None:
            raise AnalysisFailure("Неизвестное задание")
        context = AnalysisContext(assignment)
        async with self._submit_lock:
            found = await self._store.find_idempotent(scope, key)
            if found is not None:
                if (
                    found.submission_hash, found.analyzer_id, found.config_hash,
                ) != (submission_hash(submission), analyzer_id, context.config_hash):
                    raise IdempotencyConflict("Ключ уже использован для другого запроса")
                return found

            work = AnalysisWork(submission, context, analyzer_id, self._registry.factory(analyzer_id))
            self._executor.check_capacity()
            return await _commit_even_if_disconnected(self._save_and_enqueue(work, scope, key))

    async def _save_and_enqueue(self, work: AnalysisWork, scope: str, key: str) -> AnalysisJob:
        job = await self._store.add_job(self._executor.new_job(work), work.context, scope, key)
        self._executor.enqueue(job, work)
        return job

    async def cancel(self, job_id: str) -> AnalysisJob | None:
        return await _commit_even_if_disconnected(self._cancel_and_stop(job_id))

    async def _cancel_and_stop(self, job_id: str) -> AnalysisJob | None:
        saved = await self._store.cancel_job(job_id)
        if saved is not None and saved.status == "cancelled":
            self._executor.cancel(job_id)
        return saved

    async def recover(self) -> None:
        for saved in await self._store.recover():
            job = saved.job
            try:
                if (
                    submission_hash(saved.submission) != job.submission_hash
                    or saved.context.config_hash != job.config_hash
                ):
                    raise AnalysisFailure("Сохранённые данные не соответствуют заданию")
                work = AnalysisWork(
                    saved.submission, saved.context, job.analyzer_id, self._registry.factory(job.analyzer_id),
                )
            except AnalysisFailure as exc:
                await self._store.save_transition(
                    replace(job, status="failed", finished_at=utc_now().isoformat(), error=str(exc)), None,
                )
                continue
            await self._executor.wait_for_capacity()
            self._executor.enqueue(job, work)

    async def close(self) -> None:
        await self._executor.aclose()
