"""Состояние одной попытки анализа."""

from dataclasses import dataclass
from typing import Literal

JobStatus = Literal["pending", "running", "succeeded", "failed", "timed_out", "cancelled"]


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
