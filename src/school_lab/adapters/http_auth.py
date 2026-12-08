"""Учебные токены из локального файла или окружения."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from school_lab.domain.models import Submission


@dataclass(frozen=True, slots=True)
class Principal:
    role: Literal["student", "teacher"]
    subject: str
    teacher_id: str | None = None

    @property
    def idempotency_scope(self) -> str:
        return f"{self.role}:{self.subject}"

    def can_view(self, submission: Submission) -> bool:
        return self.subject == (submission.student_id if self.role == "student" else submission.assignment_id)


def load_principals(path: Path) -> dict[str, Principal]:
    try:
        tokens = TypeAdapter(dict[str, Principal]).validate_json(path.read_bytes())
    except ValidationError:
        raise ValueError("Неверный формат локального файла аутентификации") from None
    return _validate_principals(tokens)


def configured_principals() -> dict[str, Principal]:
    if path := os.environ.get("SCHOOL_LAB_AUTH_FILE"):
        return load_principals(Path(path))
    student_token = os.environ["SCHOOL_LAB_STUDENT_TOKEN"]
    teacher_token = os.environ["SCHOOL_LAB_TEACHER_TOKEN"]
    if student_token == teacher_token:
        raise ValueError("Студенту и преподавателю нужны разные токены")
    return _validate_principals({
        student_token: Principal("student", os.environ.get("SCHOOL_LAB_STUDENT_ID", "student-001")),
        teacher_token: Principal(
            "teacher", os.environ.get("SCHOOL_LAB_TEACHER_ASSIGNMENT", "assignment-01"),
            os.environ.get("SCHOOL_LAB_TEACHER_ID", "teacher-001"),
        ),
    })


def _validate_principals(tokens: dict[str, Principal]) -> dict[str, Principal]:
    if not tokens or any(
        not token or any(char.isspace() for char in token) or not principal.subject.strip()
        or (principal.teacher_id is not None and (principal.role != "teacher" or not principal.teacher_id.strip()))
        for token, principal in tokens.items()
    ):
        raise ValueError("В локальном файле ожидаются токены и непустые идентификаторы")
    return tokens
