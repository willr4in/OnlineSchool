"""Учебные токены из локального файла."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from school_lab.domain.models import Submission


@dataclass(frozen=True, slots=True)
class Principal:
    role: Literal["student", "teacher"]
    subject: str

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
    if not tokens or any(
        not token or any(char.isspace() for char in token) or not principal.subject.strip()
        for token, principal in tokens.items()
    ):
        raise ValueError("В локальном файле ожидаются токены и непустые идентификаторы")
    return tokens
