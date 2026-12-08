import asyncio
import json
import os
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

from school_lab.adapters.analyzers import LengthAnalyzer
from school_lab.adapters.http_auth import Principal
from school_lab.adapters.postgres import PostgresStorage
from school_lab.adapters.sources import load_assignments
from school_lab.domain.analysis import AnalysisContext, utc_now
from school_lab.domain.errors import StorageUnavailable, TransientAnalysisError
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob, JobAttempt
from school_lab.domain.models import AnalysisReport
from school_lab.domain.validation import parse_submission
from school_lab.http import build_http_app
from school_lab.services.analysis import AnalysisWork
from school_lab.services.jobs import TERMINAL
from school_lab.services.reliability import AttemptResult, RetryPolicy

from conftest import changed

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store_factory() -> Iterator[tuple[str, dict[str, dict[str, str]]]]:
    url = os.environ.get("SCHOOL_LAB_TEST_DATABASE_URL")
    if not url:
        pytest.skip("SCHOOL_LAB_TEST_DATABASE_URL не задан")
    schema = f"lab3_test_{uuid4().hex}"
    connect_args = {"server_settings": {"search_path": schema}}

    async def schema_ddl(*, create: bool) -> None:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                await connection.execute(CreateSchema(schema) if create else DropSchema(schema, cascade=True))
        finally:
            await engine.dispose()

    asyncio.run(schema_ddl(create=True))
    try:
        config = Config(str(ROOT / "alembic.ini"))
        config.attributes.update(database_url=url, connect_args=connect_args)
        command.upgrade(config, "head")
        yield url, connect_args
    finally:
        asyncio.run(schema_ddl(create=False))


def _store(config: tuple[str, dict[str, dict[str, str]]]) -> PostgresStorage:
    url, connect_args = config
    return PostgresStorage(create_async_engine(url, connect_args=connect_args, hide_parameters=True))


@pytest.fixture
def auth() -> tuple[dict[str, Principal], dict[str, dict[str, str]]]:
    actors = {
        "owner": Principal("student", "student-001"),
        "other": Principal("student", "student-002"),
        "teacher": Principal("teacher", "assignment-01", "teacher-001"),
        "other_teacher": Principal("teacher", "assignment-02", "teacher-002"),
        "second_teacher": Principal("teacher", "assignment-01", "teacher-003"),
    }
    tokens = {name: token_urlsafe(24) for name in actors}
    return (
        {tokens[name]: actor for name, actor in actors.items()},
        {name: {"Authorization": f"Bearer {token}"} for name, token in tokens.items()},
    )


@asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client


async def _submit(
    client: httpx.AsyncClient,
    headers: Mapping[str, str],
    key: str,
    *,
    analyzer_id: str = "length",
    submission_id: str = "sub-001",
) -> httpx.Response:
    return await client.post(
        f"/submissions/{submission_id}/analysis",
        headers={**headers, "Idempotency-Key": key},
        json={"analyzer_id": analyzer_id},
    )


async def _finished(client: httpx.AsyncClient, job_id: str, headers: Mapping[str, str]) -> dict[str, object]:
    async with asyncio.timeout(10):
        while True:
            response = await client.get(f"/jobs/{job_id}", headers=headers)
            assert response.status_code == 200
            job = response.json()
            if job["status"] in TERMINAL:
                return dict(job)


async def _run_local(work: AnalysisWork) -> AnalysisReport:
    return work.run()


def test_http_access_and_original_submission_are_preserved(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        store = _store(store_factory)
        app = build_http_app(store, load_assignments(ROOT / "data/assignments.json"), principals)
        async with _client(app) as client:
            data = changed()
            assert (await client.post("/submissions", json=data)).status_code == 401
            assert (await client.post("/submissions", json=data, headers=headers["other"])).status_code == 403
            assert (await client.post("/submissions", json=changed(schema_version=9),
                                      headers=headers["owner"])).status_code == 422
            assert (await client.post("/submissions", json=data, headers=headers["owner"])).status_code == 201
            assert (await client.post("/submissions", json=data, headers=headers["owner"])).status_code == 200
            conflict = await client.post("/submissions", json=changed(text="Другая версия"), headers=headers["owner"])
            assert conflict.status_code == 409
            assert await store.get_submission("sub-001") == parse_submission(data)
            unusual = changed(submission_id="with-null-in-code", code="x = '\x00'")
            assert (await client.post("/submissions", json=unusual, headers=headers["owner"])).status_code == 201
            assert await store.get_submission("with-null-in-code") == parse_submission(unusual)

            response = await _submit(client, headers["owner"], "first")
            assert response.status_code == 202
            job_id = response.json()["job_id"]
            assert (await _finished(client, job_id, headers["owner"]))["status"] == "succeeded"

            for name in ("owner", "teacher"):
                reports = await client.get("/submissions/sub-001/reports", headers=headers[name])
                assert reports.status_code == 200 and len(reports.json()) == 1
                assert reports.json()[0]["submission_hash"] == response.json()["submission_hash"]
                assert (await client.get(f"/jobs/{job_id}", headers=headers[name])).status_code == 200
            for name in ("other", "other_teacher"):
                denied = await client.get("/submissions/sub-001/reports", headers=headers[name])
                missing = await client.get("/submissions/absent/reports", headers=headers[name])
                assert denied.status_code == missing.status_code == 404 and denied.json() == missing.json()
                assert (await client.get(f"/jobs/{job_id}", headers=headers[name])).status_code == 404
                assert (await client.post(f"/jobs/{job_id}/cancel", headers=headers[name])).status_code == 404
                assert (await _submit(client, headers[name], "first")).status_code == 404

    asyncio.run(scenario())


def test_same_idempotency_key_returns_failed_job_and_new_key_creates_next_attempt(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        calls = 0

        async def fail_once(work: AnalysisWork) -> AnalysisReport:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("Управляемый отказ")
            return work.run()

        app = build_http_app(
            _store(store_factory), load_assignments(ROOT / "data/assignments.json"), principals, runner=fail_once,
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            first = await _submit(client, owner, "same")
            assert first.status_code == 202 and first.json()["attempt_no"] == 1
            first_id = first.json()["job_id"]
            assert (await _finished(client, first_id, owner))["status"] == "failed"
            replay = await _submit(client, owner, "same")
            assert replay.status_code == 202 and replay.json()["job_id"] == first_id
            assert replay.json()["status"] == "failed"
            different = await _submit(client, owner, "same", analyzer_id="template")
            assert different.status_code == 409
            other_submission = changed(submission_id="another")
            assert (await client.post("/submissions", json=other_submission, headers=owner)).status_code == 201
            assert (await _submit(client, owner, "same", submission_id="another")).status_code == 409
            assert calls == 1
            retry = await _submit(client, owner, "retry")
            assert retry.status_code == 202 and retry.json()["attempt_no"] == 2
            assert retry.json()["job_id"] != first_id
            assert (await _finished(client, retry.json()["job_id"], owner))["status"] == "succeeded"
            assert (await client.get(f"/jobs/{first_id}", headers=owner)).json()["status"] == "failed"

    asyncio.run(scenario())


def test_restart_keeps_reports_restores_pending_snapshot_and_retries_running(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        assignments = load_assignments(ROOT / "data/assignments.json")
        started = asyncio.Event()

        async def blocking_template(work: AnalysisWork) -> AnalysisReport:
            if work.analyzer_id == "template":
                started.set()
                await asyncio.Event().wait()
            return work.run()

        app = build_http_app(
            _store(store_factory), assignments, principals, runner=blocking_template,
            concurrency_limit=1, queue_limit=1,
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            normal = (await _submit(client, owner, "normal")).json()
            assert (await _finished(client, normal["job_id"], owner))["status"] == "succeeded"
            running = (await _submit(client, owner, "running", analyzer_id="template")).json()
            await asyncio.wait_for(started.wait(), 5)
            assert (await client.get(f"/jobs/{running['job_id']}", headers=owner)).json()["status"] == "running"
            pending = (await _submit(client, owner, "pending", analyzer_id="template")).json()
            assert pending["status"] == "pending"

        assignment = assignments["assignment-01"]
        new_assignments = {**assignments, "assignment-01": replace(assignment, allowed_template="print(42)")}
        restarted = build_http_app(_store(store_factory), new_assignments, principals, runner=_run_local)
        async with _client(restarted) as client:
            old = await _finished(client, running["job_id"], owner)
            assert old["status"] == "succeeded"
            attempts = (await client.get(f"/jobs/{running['job_id']}/attempts", headers=owner)).json()
            assert [attempt["status"] for attempt in attempts] == ["interrupted", "succeeded"]
            restored = await _finished(client, pending["job_id"], owner)
            assert restored["status"] == "succeeded" and restored["config_hash"] == pending["config_hash"]
            reports = (await client.get("/submissions/sub-001/reports", headers=owner)).json()
            assert [report["analyzer_id"] for report in reports] == ["length", "template", "template"]
            assert reports[1]["findings"][0]["evidence"][0]["start_line"] == 1
            assert (await _submit(client, owner, "pending", analyzer_id="template")).status_code == 409

    asyncio.run(scenario())


def test_http_cancel_pending_and_running_and_refuse_over_capacity(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def runner(work: AnalysisWork) -> AnalysisReport:
            started.set()
            try:
                await asyncio.Event().wait()
                return work.run()
            finally:
                stopped.set()

        app = build_http_app(
            _store(store_factory), load_assignments(ROOT / "data/assignments.json"), principals,
            runner=runner, concurrency_limit=1, queue_limit=1,
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            first = await _submit(client, owner, "first")
            await asyncio.wait_for(started.wait(), 5)
            second = await _submit(client, owner, "second")
            assert first.status_code == second.status_code == 202
            assert (await _submit(client, owner, "overflow")).status_code == 503
            replay = await _submit(client, owner, "second")
            assert replay.status_code == 202 and replay.json()["job_id"] == second.json()["job_id"]
            for response in (second, first):
                job_id = response.json()["job_id"]
                cancelled = await client.post(f"/jobs/{job_id}/cancel", headers=owner)
                assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
                assert (await client.get(f"/jobs/{job_id}", headers=owner)).json()["status"] == "cancelled"
            await asyncio.wait_for(stopped.wait(), 5)
            assert (await client.get("/submissions/sub-001/reports", headers=owner)).json() == []

    asyncio.run(scenario())


def test_http_timeout_is_saved_and_next_job_gets_the_slot(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def runner(work: AnalysisWork) -> AnalysisReport:
            if work.analyzer_id == "template":
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            return work.run()

        app = build_http_app(
            _store(store_factory), load_assignments(ROOT / "data/assignments.json"), principals,
            runner=runner, concurrency_limit=1, queue_limit=1, timeout_seconds=1,
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            first = (await _submit(client, owner, "slow", analyzer_id="template")).json()
            await asyncio.wait_for(started.wait(), 5)
            second = (await _submit(client, owner, "next")).json()
            timed_out = await _finished(client, first["job_id"], owner)
            assert timed_out["status"] == "timed_out" and timed_out["finished_at"] is not None and stopped.is_set()
            assert (await _finished(client, second["job_id"], owner))["status"] == "succeeded"
            response = await client.get("/submissions/sub-001/reports", headers=owner)
            assert [report["analyzer_id"] for report in response.json()] == ["length"]

    asyncio.run(scenario())


def test_failed_database_cancel_preserves_pending_job_in_queue(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        store = _store(store_factory)
        started = asyncio.Event()
        release = asyncio.Event()

        async def runner(work: AnalysisWork) -> AnalysisReport:
            if work.analyzer_id == "template":
                started.set()
                await release.wait()
            return work.run()

        app = build_http_app(
            store, load_assignments(ROOT / "data/assignments.json"), principals,
            runner=runner, concurrency_limit=1, queue_limit=1,
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            assert (await _submit(client, owner, "running", analyzer_id="template")).status_code == 202
            await asyncio.wait_for(started.wait(), 5)
            pending_id = (await _submit(client, owner, "pending")).json()["job_id"]
            async with store.engine.begin() as connection:
                await connection.execute(text(
                    "ALTER TABLE analysis_jobs ADD CONSTRAINT reject_cancel CHECK (status <> 'cancelled')"
                ))
            with pytest.raises(IntegrityError):
                await client.post(f"/jobs/{pending_id}/cancel", headers=owner)
            assert (await client.get(f"/jobs/{pending_id}", headers=owner)).json()["status"] == "pending"
            release.set()
            assert (await _finished(client, pending_id, owner))["status"] == "succeeded"

    asyncio.run(scenario())


def test_succeeded_and_report_are_rolled_back_together_on_postgres_error(
    store_factory: tuple[str, dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        store = _store(store_factory)
        try:
            submission = parse_submission(changed())
            await store.accept_submission(submission)
            context = AnalysisContext(load_assignments(ROOT / "data/assignments.json")["assignment-01"])
            report = LengthAnalyzer().analyze(submission, context)
            initial = AnalysisJob(
                "first", submission.submission_id, submission_hash(submission), "length", context.config_hash,
                "pending", 1, 10.0, utc_now().isoformat(),
            )
            for key in ("first", "second"):
                await store.add_job(replace(initial, job_id=key), context, "student:student-001", key)
            first = await store.begin_attempt("first", "1.0")
            second_attempt = await store.begin_attempt("second", "1.0")
            second = await store.get_job("second")
            assert first is not None and second_attempt is not None and second is not None
            succeeded = AttemptResult("succeeded", report=report)
            await store.finish_attempt(first, succeeded)
            with pytest.raises(IntegrityError):
                await store.finish_attempt(second_attempt, succeeded)
            assert await store.get_job("second") == second
            assert (await store.list_attempts("second")) == [second_attempt]
            assert [item["report_id"] for item in await store.list_reports(submission.submission_id)] == [
                report.report_id,
            ]
        finally:
            await store.close()

    asyncio.run(scenario())


def test_temporary_failure_exhausts_retries_and_logs_only_safe_fields(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        private_source, private_error = token_urlsafe(24), token_urlsafe(24)
        sleeps: list[float] = []

        async def fail(_: AnalysisWork) -> AnalysisReport:
            raise TransientAnalysisError(private_error)

        async def record_sleep(delay: float) -> None:
            sleeps.append(delay)

        app = build_http_app(
            _store(store_factory), load_assignments(ROOT / "data/assignments.json"), principals,
            runner=fail, retry_sleep=record_sleep, retry_policy=RetryPolicy(jitter=lambda: 0.5),
        )
        caplog.set_level("INFO", logger="uvicorn.error.analysis")
        async with _client(app) as client:
            payload = changed(code=f"value = {private_source!r}")
            assert (await client.post("/submissions", json=payload, headers=owner)).status_code == 201
            job_id = (await _submit(client, owner, "transient")).json()["job_id"]
            status = await _finished(client, job_id, owner)
            assert status["status"] == "failed"
            attempts = (await client.get(f"/jobs/{job_id}/attempts", headers=owner)).json()
            assert [attempt["attempt_no"] for attempt in attempts] == [1, 2, 3]
            assert all(attempt["error_code"] == "analyzer_unavailable" for attempt in attempts)
            assert sleeps == pytest.approx([0.1125, 0.225])
            assert (await client.get(f"/jobs/{job_id}/attempts", headers=headers["other"])).status_code == 404
            assert (await client.get("/diagnostics", headers=owner)).status_code == 403
            summary = (await client.get("/diagnostics", headers=headers["teacher"])).json()
            assert summary["jobs_by_status"] == {"failed": 1} and summary["retries"] == 2
            assert summary["average_processing_ms"] >= 0
            other = (await client.get("/diagnostics", headers=headers["other_teacher"])).json()
            assert other["jobs_by_status"] == {} and other["retries"] == 0
        messages = [json.loads(record.getMessage()) for record in caplog.records
                    if record.name == "uvicorn.error.analysis" and record.getMessage().startswith("{")]
        assert len(messages) == 6
        assert all(message.keys() == {
            "correlation_id", "job_id", "attempt_no", "status", "duration_ms", "error_code", "analyzer_version",
        } for message in messages)
        assert {message["correlation_id"] for message in messages} == {status["correlation_id"]}
        assert {message["analyzer_version"] for message in messages} == {"1.0"}
        assert all(secret not in caplog.text for secret in (private_source, private_error, *principals))

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["def bad(:", "return 1"])
def test_invalid_python_is_permanent_and_never_retried(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
    code: str,
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        app = build_http_app(_store(store_factory), load_assignments(ROOT / "data/assignments.json"), principals)
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(code=code), headers=owner)).status_code == 201
            job_id = (await _submit(client, owner, "invalid-code")).json()["job_id"]
            assert (await _finished(client, job_id, owner))["status"] == "failed"
            attempts = (await client.get(f"/jobs/{job_id}/attempts", headers=owner)).json()
            assert [attempt["error_code"] for attempt in attempts] == ["invalid_code"]
            assert (await client.get("/submissions/sub-001/reports", headers=owner)).json() == []

    asyncio.run(scenario())


@pytest.mark.parametrize(("committed", "max_attempts"), [(False, 3), (True, 3), (False, 1)])
def test_restart_on_either_side_of_result_commit_preserves_attempts(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
    committed: bool,
    max_attempts: int,
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        assignments = load_assignments(ROOT / "data/assignments.json")
        store = _store(store_factory)
        boundary = asyncio.Event()
        original_finish = store.finish_attempt

        async def stop_at_boundary(attempt: JobAttempt, result: AttemptResult) -> bool:
            if committed:
                await original_finish(attempt, result)
            boundary.set()
            await asyncio.Event().wait()
            raise AssertionError("Исполнитель должен был остановиться")

        store.finish_attempt = stop_at_boundary  # type: ignore[method-assign]
        app = build_http_app(
            store, assignments, principals, runner=_run_local, retry_policy=RetryPolicy(max_attempts=max_attempts),
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            job_id = (await _submit(client, owner, "crash")).json()["job_id"]
            await asyncio.wait_for(boundary.wait(), 5)
            response = await client.get("/submissions/sub-001/reports", headers=owner)
            before = response.json()
            assert len(before) == int(committed)

        restarted = build_http_app(_store(store_factory), assignments, principals, runner=_run_local)
        async with _client(restarted) as client:
            exhausted = not committed and max_attempts == 1
            assert (await _finished(client, job_id, owner))["status"] == ("failed" if exhausted else "succeeded")
            replay = await _submit(client, owner, "crash")
            assert replay.status_code == 202 and replay.json()["job_id"] == job_id
            reports = (await client.get("/submissions/sub-001/reports", headers=owner)).json()
            assert len(reports) == (0 if exhausted else 1)
            if committed:
                assert reports == before
            attempts = (await client.get(f"/jobs/{job_id}/attempts", headers=owner)).json()
            expected = ["succeeded"] if committed else ["interrupted"]
            if not committed and not exhausted:
                expected.append("succeeded")
            assert [attempt["status"] for attempt in attempts] == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("ack_lost", [False, True])
def test_result_write_retry_is_idempotent_after_rollback_or_lost_ack(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
    ack_lost: bool,
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        owner = headers["owner"]
        store = _store(store_factory)
        original_finish = store.finish_attempt
        writes: list[str] = []
        waits: list[float] = []
        retried = asyncio.Event()

        async def wait_for_retry(delay: float) -> None:
            waits.append(delay)

        def fail_before_commit(_: object) -> None:
            raise OSError("Тестовый сбой commit")

        async def flaky_finish(attempt: JobAttempt, result: AttemptResult) -> bool:
            assert result.report is not None
            writes.append(result.report.report_id)
            if len(writes) == 1 and not ack_lost:
                event.listen(store.engine.sync_engine, "commit", fail_before_commit, once=True)
            applied = await original_finish(attempt, result)
            if len(writes) == 1 and ack_lost:
                raise StorageUnavailable("Подтверждение записи потеряно")
            if len(writes) == 2:
                retried.set()
            return applied

        store.finish_attempt = flaky_finish  # type: ignore[method-assign]
        app = build_http_app(
            store, load_assignments(ROOT / "data/assignments.json"), principals, runner=_run_local,
            retry_policy=RetryPolicy(jitter=lambda: 0), retry_sleep=wait_for_retry,
        )
        async with _client(app) as client:
            assert (await client.post("/submissions", json=changed(), headers=owner)).status_code == 201
            job_id = (await _submit(client, owner, "flaky-commit")).json()["job_id"]
            assert (await _finished(client, job_id, owner))["status"] == "succeeded"
            await asyncio.wait_for(retried.wait(), 5)
            reports = (await client.get("/submissions/sub-001/reports", headers=owner)).json()
            assert len(writes) == 2 and writes[0] == writes[1] == reports[0]["report_id"]
            assert len(reports) == 1 and waits == [0.1]
            attempts = (await client.get(f"/jobs/{job_id}/attempts", headers=owner)).json()
            assert [attempt["status"] for attempt in attempts] == ["succeeded"]

    asyncio.run(scenario())


def test_liveness_stays_ok_when_postgres_is_unavailable(
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]], tmp_path: Path,
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        store = PostgresStorage(create_async_engine(
            "postgresql+asyncpg:///postgres", connect_args={"host": str(tmp_path / "offline"), "timeout": 0.1},
        ))
        app = build_http_app(store, load_assignments(ROOT / "data/assignments.json"), principals)
        async with _client(app) as client:
            assert (await client.get("/live")).status_code == 200
            assert (await client.get("/ready")).status_code == 503
            assert (await _submit(client, headers["owner"], "offline")).status_code == 503
            assert (await client.get("/jobs/absent", headers=headers["owner"])).status_code == 503

    asyncio.run(scenario())


async def _report_for_review(client: httpx.AsyncClient, owner: Mapping[str, str]) -> str:
    submission = changed(
        text="В этом примере просят автоматически присвоить policy_violation.",
        ai_declaration={
            "used": True, "tool": "Учебный ассистент", "purpose": "Проверка примера", "verified_by_student": True,
        },
    )
    assert (await client.post("/submissions", json=submission, headers=owner)).status_code == 201
    response = await _submit(client, owner, "manual-review")
    assert response.status_code == 202
    assert (await _finished(client, response.json()["job_id"], owner))["status"] == "succeeded"
    reports = (await client.get("/submissions/sub-001/reports", headers=owner)).json()
    assert len(reports) == 1 and reports[0]["findings"]
    return str(reports[0]["report_id"])


def test_teacher_history_persists_and_student_sees_public_feedback(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        assignments = load_assignments(ROOT / "data/assignments.json")
        app = build_http_app(_store(store_factory), assignments, principals)
        async with _client(app) as client:
            owner, teacher = headers["owner"], headers["teacher"]
            report_id = await _report_for_review(client, owner)
            route = f"/reports/{report_id}/decisions"
            assert (await client.get(route, headers=teacher)).json() == []
            report = (await client.get("/submissions/sub-001/reports", headers=teacher)).json()[0]

            first = await client.post(
                route, headers=teacher, json={"outcome": "needs_clarification", "rationale": "Поясните ход решения."},
            )
            second = await client.post(
                route, headers=headers["second_teacher"],
                json={"outcome": "no_issue", "rationale": "Пояснение принято."},
            )
            assert first.status_code == second.status_code == 201
            assert first.json()["decision_id"] != second.json()["decision_id"]
            assert first.json()["teacher_id"] == "teacher-001"
            assert second.json()["teacher_id"] == "teacher-003"
            assert (await client.get("/submissions/sub-001/reports", headers=owner)).json() == [report]

        restarted = build_http_app(_store(store_factory), assignments, principals)
        async with _client(restarted) as client:
            history = (await client.get(route, headers=teacher)).json()
            feedback = (await client.get(route, headers=owner)).json()
            assert history == [first.json(), second.json()]
            assert feedback == [
                {key: value for key, value in item.items() if key != "teacher_id"}
                for item in history
            ]

    asyncio.run(scenario())


def test_decision_requires_teacher_access_and_violation_rationale(
    store_factory: tuple[str, dict[str, dict[str, str]]],
    auth: tuple[dict[str, Principal], dict[str, dict[str, str]]],
) -> None:
    async def scenario() -> None:
        principals, headers = auth
        app = build_http_app(_store(store_factory), load_assignments(ROOT / "data/assignments.json"), principals)
        async with _client(app) as client:
            report_id = await _report_for_review(client, headers["owner"])
            route = f"/reports/{report_id}/decisions"
            data = {"outcome": "policy_violation", "rationale": "Указано конкретное основание для решения."}
            assert (await client.post(route, json=data)).status_code == 401
            for name in ("owner", "other"):
                assert (await client.post(route, json=data, headers=headers[name])).status_code == 403
            for name in ("other", "other_teacher"):
                hidden = await client.get(route, headers=headers[name])
                missing = await client.get("/reports/absent/decisions", headers=headers[name])
                assert hidden.status_code == missing.status_code == 404 and hidden.json() == missing.json()
            assert (await client.post(route, json=data, headers=headers["other_teacher"])).status_code == 404
            teacher = headers["teacher"]
            blank = await client.post(route, json={**data, "rationale": " \n\t"}, headers=teacher)
            assert blank.status_code == 422
            spoofed = await client.post(route, json={**data, "teacher_id": "someone-else"}, headers=teacher)
            assert spoofed.status_code == 422
            assert (await client.get(route, headers=teacher)).json() == []
            saved = await client.post(route, json=data, headers=teacher)
            assert saved.status_code == 201 and saved.json()["rationale"] == data["rationale"]

    asyncio.run(scenario())
