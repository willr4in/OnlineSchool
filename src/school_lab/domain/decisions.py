"""Решение преподавателя по готовому отчёту."""

from dataclasses import dataclass
from typing import Literal

DecisionOutcome = Literal["no_issue", "needs_clarification", "policy_violation"]


@dataclass(frozen=True, slots=True)
class TeacherDecision:
    decision_id: str
    report_id: str
    teacher_id: str
    outcome: DecisionOutcome
    rationale: str
    created_at: str

    def __post_init__(self) -> None:
        if self.outcome == "policy_violation" and not self.rationale.strip():
            raise ValueError("Для policy_violation нужно указать обоснование")
