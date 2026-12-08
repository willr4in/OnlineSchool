import re
from secrets import token_urlsafe

import pytest
from sqlalchemy.engine import URL

from school_lab.adapters.http_auth import configured_principals
from school_lab.adapters.settings import database_url
from school_lab.domain.decisions import TeacherDecision


@pytest.mark.parametrize("rationale", ["", " \t\n", "\u00a0"])
def test_policy_violation_requires_rationale(rationale: str) -> None:
    with pytest.raises(ValueError, match="обоснование"):
        TeacherDecision("decision", "report", "teacher", "policy_violation", rationale, "2026-12-01T10:00:00+00:00")


def test_release_principals_take_identity_and_tokens_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    student, teacher = token_urlsafe(24), token_urlsafe(24)
    monkeypatch.delenv("SCHOOL_LAB_AUTH_FILE", raising=False)
    monkeypatch.setenv("SCHOOL_LAB_STUDENT_TOKEN", student)
    monkeypatch.setenv("SCHOOL_LAB_TEACHER_TOKEN", teacher)
    monkeypatch.setenv("SCHOOL_LAB_STUDENT_ID", "student-release")
    monkeypatch.setenv("SCHOOL_LAB_TEACHER_ASSIGNMENT", "assignment-release")
    monkeypatch.setenv("SCHOOL_LAB_TEACHER_ID", "teacher-release")
    principals = configured_principals()

    assert principals[student].role == "student"
    assert principals[student].subject == "student-release"
    assert principals[teacher].subject == "assignment-release"
    assert principals[teacher].teacher_id == "teacher-release"

    monkeypatch.setenv("SCHOOL_LAB_TEACHER_TOKEN", student)
    with pytest.raises(ValueError, match="разные токены"):
        configured_principals()


def test_database_url_accepts_special_characters_without_exposing_password(monkeypatch: pytest.MonkeyPatch) -> None:
    password = token_urlsafe(16) + "@/?:%"
    monkeypatch.delenv("SCHOOL_LAB_DATABASE_URL", raising=False)
    monkeypatch.setenv("SCHOOL_LAB_DB_HOST", "db")
    monkeypatch.setenv("SCHOOL_LAB_DB_PORT", "5432")
    monkeypatch.setenv("SCHOOL_LAB_DB_NAME", "school_lab")
    monkeypatch.setenv("SCHOOL_LAB_DB_USER", "schoollab")
    monkeypatch.setenv("SCHOOL_LAB_DB_PASSWORD", password)

    url = database_url()
    assert isinstance(url, URL) and url.password == password
    assert re.fullmatch(r"postgresql\+asyncpg://schoollab:\*\*\*@db:5432/school_lab", str(url))
