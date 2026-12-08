"""Состояние одной попытки анализа."""

from dataclasses import dataclass
from typing import Literal

JobStatus = Literal["pending", "running", "succeeded", "failed", "timed_out", "cancelled"]
AttemptStatus = Literal["running", "succeeded", "failed", "timed_out", "cancelled", "interrupted"]


@dataclass(frozen=True, slots=True)
class AnalysisJob:
    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    status: JobStatus
    attempt_no: int
    timeout_seconds: float
    queued_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    correlation_id: str | None = None
    max_attempts: int = 1
    retry_at: str | None = None


@dataclass(frozen=True, slots=True)
class JobAttempt:
    job_id: str
    attempt_no: int
    status: AttemptStatus
    started_at: str
    finished_at: str | None = None
    error_code: str | None = None
    analyzer_version: str | None = None
