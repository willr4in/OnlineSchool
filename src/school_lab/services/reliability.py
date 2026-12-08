"""Политика повторов и завершение сохранённых попыток анализа."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from logging import getLogger
from math import isfinite
from random import random
from time import perf_counter
from typing import Protocol

from school_lab.domain.analysis import utc_now
from school_lab.domain.errors import InvalidAnalysisCode, StorageUnavailable, TransientAnalysisError
from school_lab.domain.jobs import AnalysisJob, AttemptStatus, JobAttempt
from school_lab.domain.models import AnalysisReport
from school_lab.services.analysis import AnalysisWork
from school_lab.services.jobs import AnalysisRunner

logger = getLogger("uvicorn.error.analysis")


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.1
    max_delay: float = 2.0
    jitter: Callable[[], float] = random

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 10:
            raise ValueError("max_attempts должен быть от 1 до 10")
        if not (isfinite(self.max_delay) and 0 <= self.base_delay <= self.max_delay):
            raise ValueError("Задержки повторов должны быть конечными и неотрицательными")

    def delay(self, attempt_no: int) -> float:
        exponential = self.base_delay * 2.0 ** (attempt_no - 1)
        return min(self.max_delay, exponential * (1 + 0.25 * self.jitter()))


@dataclass(frozen=True, slots=True)
class AttemptResult:
    status: AttemptStatus
    error_code: str | None = None
    error: str | None = None
    report: AnalysisReport | None = None
    retry_at: str | None = None


class AttemptStorage(Protocol):
    async def begin_attempt(self, job_id: str, analyzer_version: str | None) -> JobAttempt | None: ...
    async def finish_attempt(self, attempt: JobAttempt, result: AttemptResult) -> bool: ...


def log_attempt(
    job: AnalysisJob,
    attempt: JobAttempt | None,
    *,
    status: str,
    duration_ms: float,
    error_code: str | None = None,
    analyzer_version: str | None = None,
) -> None:
    logger.info("%s", json.dumps({
        "correlation_id": job.correlation_id or job.job_id,
        "job_id": job.job_id,
        "attempt_no": attempt.attempt_no if attempt else None,
        "status": status,
        "duration_ms": round(duration_ms, 2),
        "error_code": error_code,
        "analyzer_version": analyzer_version or (attempt.analyzer_version if attempt else None),
    }, ensure_ascii=False))


class ReliableExecution:
    def __init__(
        self,
        store: AttemptStorage,
        runner: AnalysisRunner,
        policy: RetryPolicy,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._runner = runner
        self._policy = policy
        self._sleep = sleep
        self.recovery_required = False

    async def _write[Result](self, operation: Callable[[], Awaitable[Result]]) -> Result:
        for number in range(1, self._policy.max_attempts):
            try:
                return await operation()
            except StorageUnavailable:
                await self._sleep(self._policy.delay(number))
        return await operation()

    async def run(self, job: AnalysisJob, work: AnalysisWork) -> None:
        if job.retry_at is not None:
            remaining = (datetime.fromisoformat(job.retry_at) - utc_now()).total_seconds()
            if remaining > 0:
                await self._sleep(remaining)
        version = getattr(work.factory, "analyzer_version", None)
        version = version if isinstance(version, str) else None
        while True:
            attempt = None
            start = perf_counter()
            try:
                attempt = await self._write(lambda: self._store.begin_attempt(job.job_id, version))
                if attempt is None:
                    return
                log_attempt(job, attempt, status="running", duration_ms=0)
                result, delay = await self._analyze(job, work, attempt.attempt_no)
                applied = await self._write(partial(self._store.finish_attempt, attempt, result))
            except asyncio.CancelledError:
                if attempt is not None:
                    log_attempt(job, attempt, status="stopped", duration_ms=(perf_counter() - start) * 1000)
                raise
            except Exception as exc:
                self.recovery_required = True
                code = "storage_unavailable" if isinstance(exc, StorageUnavailable) else "storage_write_failed"
                log_attempt(
                    job, attempt, status="interrupted", duration_ms=(perf_counter() - start) * 1000,
                    error_code=code, analyzer_version=version,
                )
                return
            if not applied:
                return
            log_attempt(
                job, attempt, status=result.status, duration_ms=(perf_counter() - start) * 1000,
                error_code=result.error_code,
                analyzer_version=result.report.analyzer_version if result.report else None,
            )
            if result.retry_at is None:
                return
            await self._sleep(delay)

    async def _analyze(self, job: AnalysisJob, work: AnalysisWork, attempt_no: int) -> tuple[AttemptResult, float]:
        retry = False
        try:
            async with asyncio.timeout(job.timeout_seconds):
                report = await self._runner(work)
                if (
                    not isinstance(report, AnalysisReport)
                    or (report.submission_id, report.submission_hash, report.analyzer_id, report.config_hash)
                    != (job.submission_id, job.submission_hash, job.analyzer_id, job.config_hash)
                ):
                    return AttemptResult("failed", "invalid_report", "Отчёт не соответствует заданию"), 0
                return AttemptResult("succeeded", report=report), 0
        except TimeoutError:
            status: AttemptStatus = "timed_out"
            code, message = "analysis_timeout", "Истёк тайм-аут анализа"
            retry = True
        except TransientAnalysisError:
            status = "failed"
            code, message = "analyzer_unavailable", "Анализатор временно недоступен"
            retry = True
        except InvalidAnalysisCode:
            status = "failed"
            code, message = "invalid_code", "Некорректный синтаксис Python"
        except Exception:
            status = "failed"
            code, message = "analysis_failed", "Ошибка анализа"
        if retry and attempt_no < job.max_attempts:
            delay = self._policy.delay(attempt_no)
            retry_at = (utc_now() + timedelta(seconds=delay)).isoformat()
            return AttemptResult(status, code, message, retry_at=retry_at), delay
        return AttemptResult(status, code, message), 0
