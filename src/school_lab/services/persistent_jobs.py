"""Постановка заданий с сохранением состояния и восстановлением очереди."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol
from uuid import uuid4

from school_lab.domain.analysis import AnalysisContext
from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob
from school_lab.domain.models import Assignment, Submission
from school_lab.services.analysis import AnalysisWork, AnalyzerRegistry
from school_lab.services.jobs import AnalysisJobService, AnalysisRunner
from school_lab.services.reliability import AttemptStorage, ReliableExecution, RetryPolicy


@dataclass(frozen=True, slots=True)
class PendingAnalysis:
    job: AnalysisJob
    submission: Submission
    context: AnalysisContext


class AnalysisStorage(AttemptStorage, Protocol):
    async def find_idempotent(self, scope: str, key: str) -> AnalysisJob | None: ...
    async def add_job(self, job: AnalysisJob, context: AnalysisContext, scope: str, key: str) -> AnalysisJob: ...
    async def fail_pending(self, job_id: str, message: str) -> None: ...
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
        retry_policy: RetryPolicy,
        retry_sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self._store = store
        self._assignments = assignments
        self._registry = registry
        self._submit_lock = asyncio.Lock()
        self._retry_policy = retry_policy
        self._execution = ReliableExecution(store, runner, retry_policy, sleep=retry_sleep)
        self._executor = AnalysisJobService(
            None, runner, concurrency_limit=concurrency_limit, queue_limit=queue_limit,
            timeout_seconds=timeout_seconds, execute_job=self._execution.run,
        )

    @property
    def recovery_required(self) -> bool:
        return self._execution.recovery_required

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
        new = replace(self._executor.new_job(work), max_attempts=self._retry_policy.max_attempts,
                      correlation_id=uuid4().hex)
        job = await self._store.add_job(new, work.context, scope, key)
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
                await self._store.fail_pending(job.job_id, str(exc))
                continue
            await self._executor.wait_for_capacity()
            self._executor.enqueue(job, work)

    async def close(self) -> None:
        await self._executor.aclose()
