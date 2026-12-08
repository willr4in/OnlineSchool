"""Учебный сценарий от сдачи до обратной связи преподавателя."""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.request import Request, urlopen
from uuid import uuid4

DATA = Path(__file__).resolve().parents[1] / "data"


def request(
    base_url: str,
    path: str,
    token: str,
    *,
    payload: Mapping[str, object] | None = None,
    idempotency_key: str | None = None,
) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(dict(payload)).encode()
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    with urlopen(Request(f"{base_url}{path}", data=body, headers=headers), timeout=5) as response:
        return json.load(response)


def main() -> None:
    base_url = os.environ.get(
        "SCHOOL_LAB_BASE_URL", f"http://127.0.0.1:{os.environ.get('SCHOOL_LAB_HTTP_PORT', '8000')}",
    ).rstrip("/")
    student = os.environ["SCHOOL_LAB_STUDENT_TOKEN"]
    teacher = os.environ["SCHOOL_LAB_TEACHER_TOKEN"]
    with (DATA / "submissions.jsonl").open(encoding="utf-8") as file:
        submission = json.loads(file.readline())
    submission_id = f"demo-{uuid4().hex[:12]}"
    submission.update(
        submission_id=submission_id,
        ai_declaration={
            "used": True, "tool": "Учебный ассистент", "purpose": "Проверка примера", "verified_by_student": True,
        },
    )
    request(base_url, "/submissions", student, payload=submission)
    job = request(
        base_url, f"/submissions/{submission_id}/analysis", student,
        payload={"analyzer_id": "length"}, idempotency_key=uuid4().hex,
    )
    deadline = monotonic() + 30
    while job["status"] in ("pending", "running") and monotonic() < deadline:
        sleep(0.1)
        job = request(base_url, f"/jobs/{job['job_id']}", student)
    if job["status"] != "succeeded":
        raise RuntimeError(f"Анализ не завершился успешно. Статус {job['status']}")

    reports_path = f"/submissions/{submission_id}/reports"
    report = request(base_url, reports_path, teacher)[0]
    decision_path = f"/reports/{report['report_id']}/decisions"
    for decision in (
        {"outcome": "needs_clarification", "rationale": "Уточните, как проверили результат."},
        {"outcome": "no_issue", "rationale": "Пояснение принято."},
    ):
        request(base_url, decision_path, teacher, payload=decision)

    print(json.dumps({
        "submission_id": submission_id,
        "job_id": job["job_id"],
        "report": request(base_url, reports_path, student)[0],
        "feedback": request(base_url, decision_path, student),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
