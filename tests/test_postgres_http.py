import asyncio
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
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

from school_lab.adapters.analyzers import LengthAnalyzer
from school_lab.adapters.http_auth import Principal
from school_lab.adapters.postgres import PostgresStorage
from school_lab.adapters.sources import load_assignments
from school_lab.domain.analysis import AnalysisContext, utc_now
from school_lab.domain.hashing import submission_hash
from school_lab.domain.jobs import AnalysisJob
from school_lab.domain.models import AnalysisReport
from school_lab.domain.validation import parse_submission
from school_lab.http import build_http_app
from school_lab.services.analysis import AnalysisWork
from school_lab.services.jobs import TERMINAL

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
        "teacher": Principal("teacher", "assignment-01"),
        "other_teacher": Principal("teacher", "assignment-02"),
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


def test_restart_keeps_reports_restores_pending_snapshot_and_marks_running_failed(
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
            old = (await client.get(f"/jobs/{running['job_id']}", headers=owner)).json()
            assert old["status"] == "failed" and "перезапуском" in old["error"]
            restored = await _finished(client, pending["job_id"], owner)
            assert restored["status"] == "succeeded" and restored["config_hash"] == pending["config_hash"]
            reports = (await client.get("/submissions/sub-001/reports", headers=owner)).json()
            assert [report["analyzer_id"] for report in reports] == ["length", "template"]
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
                queued = await store.add_job(replace(initial, job_id=key), context, "student:student-001", key)
                running = replace(queued, status="running", started_at=utc_now().isoformat())
                await store.save_transition(running, None)
            first = await store.get_job("first")
            second = await store.get_job("second")
            assert first is not None and second is not None
            finished_at = utc_now().isoformat()
            await store.save_transition(replace(first, status="succeeded", finished_at=finished_at), report)
            with pytest.raises(IntegrityError):
                await store.save_transition(replace(second, status="succeeded", finished_at=finished_at), report)
            assert await store.get_job("second") == second
            assert [item["report_id"] for item in await store.list_reports(submission.submission_id)] == [
                report.report_id,
            ]
        finally:
            await store.close()

    asyncio.run(scenario())
