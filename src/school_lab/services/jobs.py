"""Очередь и история заданий в памяти одного event loop."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from logging import getLogger
from math import isfinite
from types import TracebackType
from typing import Self
from uuid import uuid4

from school_lab.domain.analysis import utc_now
from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob, JobStatus
from school_lab.domain.models import AnalysisReport
from school_lab.services.analysis import AnalysisWork

AnalysisRunner = Callable[[AnalysisWork], Awaitable[AnalysisReport]]
PrepareAnalysis = Callable[[str, str], AnalysisWork]
SaveTransition = Callable[[AnalysisJob, AnalysisReport | None], Awaitable[None]]
TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled"})
logger = getLogger(__name__)


class JobQueueFull(Exception):
    """Очередь ожидающих задач заполнена."""


class JobServiceClosed(Exception):
    """Постановка закрыта."""


@dataclass(slots=True)
class _Record:
    job: AnalysisJob
    done: asyncio.Future[AnalysisJob]
    report: AnalysisReport | None = None


class AnalysisJobService:
    def __init__(
        self,
        prepare: PrepareAnalysis | None,
        runner: AnalysisRunner,
        *,
        concurrency_limit: int,
        queue_limit: int,
        timeout_seconds: float,
        save_transition: SaveTransition | None = None,
    ) -> None:
        if concurrency_limit < 1 or queue_limit < 0:
            raise ValueError("concurrency_limit должен быть положительным, queue_limit — неотрицательным")
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds должен быть конечным положительным числом")
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.timeout_seconds = timeout_seconds
        self._prepare = prepare
        self._runner = runner
        self._save_transition = save_transition
        self._pending: OrderedDict[str, AnalysisWork] = OrderedDict()
        self._active: dict[str, asyncio.Task[None]] = {}
        self._records: dict[str, _Record] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def _running_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("Исполнитель привязан к другому event loop")
        return loop

    def check_capacity(self) -> None:
        self._running_loop()
        if self._closed:
            raise JobServiceClosed("Исполнитель остановлен")
        if self._is_full():
            raise JobQueueFull("Очередь анализа заполнена")

    def _is_full(self) -> bool:
        return len(self._active) >= self.concurrency_limit and len(self._pending) >= self.queue_limit

    async def wait_for_capacity(self) -> None:
        while self._is_full() and not self._closed:
            await asyncio.wait(tuple(self._active.values()), return_when=asyncio.FIRST_COMPLETED)
        self.check_capacity()

    def submit(self, submission_id: str, analyzer_id: str) -> AnalysisJob:
        self.check_capacity()
        if self._prepare is None:
            raise RuntimeError("Исполнитель принимает только подготовленные задания")
        work = self._prepare(submission_id, analyzer_id)
        job = self.new_job(work)
        self.enqueue(job, work)
        return job

    def new_job(self, work: AnalysisWork) -> AnalysisJob:
        return AnalysisJob(
            job_id=uuid4().hex,
            submission_id=work.submission.submission_id,
            submission_hash=submission_hash(work.submission),
            analyzer_id=work.analyzer_id,
            config_hash=work.context.config_hash,
            status="pending",
            attempt_no=1,
            timeout_seconds=self.timeout_seconds,
            queued_at=utc_now().isoformat(),
        )

    def enqueue(self, job: AnalysisJob, work: AnalysisWork) -> None:
        self.check_capacity()
        if job.status != "pending" or job.job_id in self._records:
            raise ValueError("Можно поставить только новое ожидающее задание")
        loop = self._running_loop()
        self._records[job.job_id] = _Record(job, loop.create_future())
        self._pending[job.job_id] = work
        self._dispatch()

    def get(self, job_id: str) -> AnalysisJob | None:
        record = self._records.get(job_id)
        return record.job if record is not None else None

    def get_report(self, job_id: str) -> AnalysisReport | None:
        record = self._records.get(job_id)
        return record.report if record is not None else None

    async def wait(self, job_id: str) -> AnalysisJob:
        """Дожидается результата и освобождения слота, даже после отмены."""
        self._running_loop()
        return await asyncio.shield(self._records[job_id].done)

    def cancel(self, job_id: str) -> AnalysisJob | None:
        self._running_loop()
        record = self._records.get(job_id)
        if record is None:
            return None
        if record.job.status in TERMINAL:
            return record.job

        task = self._active.get(job_id)
        if task is not None and task.cancelling():
            return record.job  # Тайм-аут уже завершает работу адаптера.
        self._finish(record, "cancelled")
        if self._pending.pop(job_id, None) is not None:
            record.done.set_result(record.job)
            if self._save_transition is not None:
                del self._records[job_id]
        elif task is not None:
            task.cancel()
        return record.job

    async def __aenter__(self) -> Self:
        self._running_loop()
        if self._closed:
            raise JobServiceClosed("Исполнитель остановлен")
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        self._running_loop()
        self._closed = True
        for job_id in (*self._pending, *self._active):
            self.cancel(job_id)
        group = asyncio.gather(*self._active.values(), return_exceptions=True)
        try:
            await asyncio.shield(group)
        except asyncio.CancelledError:
            await group
            raise

    def _dispatch(self) -> None:
        while not self._closed and self._pending and len(self._active) < self.concurrency_limit:
            job_id, work = self._pending.popitem(last=False)
            task = asyncio.create_task(self._run(job_id, work), name=f"analysis:{job_id}")
            self._active[job_id] = task
            task.add_done_callback(partial(self._retire, job_id))

    async def _run(self, job_id: str, work: AnalysisWork) -> None:
        record = self._records[job_id]
        record.job = replace(record.job, status="running", started_at=utc_now().isoformat())
        deadline = asyncio.timeout(record.job.timeout_seconds)
        try:
            if self._save_transition is not None:
                await self._save_transition(record.job, None)
            async with deadline:
                report = await self._runner(work)
                if (
                    not isinstance(report, AnalysisReport)
                    or report.submission_id != record.job.submission_id
                    or report.submission_hash != record.job.submission_hash
                    or report.analyzer_id != record.job.analyzer_id
                    or report.config_hash != record.job.config_hash
                ):
                    raise AnalysisFailure("Отчёт не соответствует заданию")
        except asyncio.CancelledError:
            self._finish(record, "cancelled")
            raise
        except TimeoutError as exc:
            if deadline.expired():
                self._finish(record, "timed_out", "Истёк тайм-аут анализа")
            else:
                self._finish(record, "failed", f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            self._finish(record, "failed", f"{type(exc).__name__}: {exc}")
        else:
            if record.job.status not in TERMINAL:
                record.report = report
                self._finish(record, "succeeded")
        finally:
            if self._save_transition is not None and (not self._closed or record.job.status != "cancelled"):
                await self._persist_finish(record, self._save_transition)

    async def _persist_finish(self, record: _Record, save: SaveTransition) -> None:
        try:
            await save(record.job, record.report)
        except Exception:
            logger.exception("Не удалось сохранить состояние задания %s", record.job.job_id)
            record.report = None
            record.job = replace(record.job, status="failed", error="Не удалось сохранить результат анализа")
            try:
                await save(record.job, None)
            except Exception:
                logger.exception("Не удалось сохранить ошибку задания %s", record.job.job_id)

    def _retire(self, job_id: str, task: asyncio.Task[None]) -> None:
        del self._active[job_id]
        record = self._records[job_id]
        if task.cancelled():
            self._finish(record, "cancelled")
        record.done.set_result(record.job)
        if self._save_transition is not None:
            del self._records[job_id]
        self._dispatch()

    @staticmethod
    def _finish(record: _Record, status: JobStatus, error: str | None = None) -> None:
        if record.job.status not in TERMINAL:
            record.job = replace(record.job, status=status, finished_at=utc_now().isoformat(), error=error)
