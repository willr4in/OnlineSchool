import asyncio
from functools import partial
from multiprocessing import active_children, get_context
from multiprocessing.synchronize import Event as ProcessEvent

import pytest

from school_lab.adapters.analyzers import LengthAnalyzer
from school_lab.app import Application, build_application
from school_lab.domain.analysis import AnalysisContext
from school_lab.domain.jobs import AnalysisJob
from school_lab.domain.models import AnalysisReport, Assignment, Submission
from school_lab.services.analysis import AnalysisWork
from school_lab.services.jobs import JobQueueFull, JobServiceClosed

from conftest import changed

ASSIGNMENT = Assignment("assignment-01", "Сумма квадратов", "", ())


class ControlledRunner:
    def __init__(self, *, fails: set[str] | None = None) -> None:
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.gates: dict[str, asyncio.Event] = {}
        self.active = 0
        self.peak = 0
        self.fails = fails or set()

    async def __call__(self, work: AnalysisWork) -> AnalysisReport:
        submission_id = work.submission.submission_id
        self.active += 1
        self.peak = max(self.peak, self.active)
        gate = self.gates[submission_id] = asyncio.Event()
        self.started.put_nowait(submission_id)
        try:
            await gate.wait()
            if submission_id in self.fails:
                raise RuntimeError("управляемая ошибка анализатора")
            return work.run()
        finally:
            self.active -= 1


def _app_with_submissions(count: int) -> Application:
    app = build_application({ASSIGNMENT.assignment_id: ASSIGNMENT})
    for i in range(count):
        app.submission_service.accept(changed(submission_id=f"job-sub-{i}"))
    return app


def test_twenty_jobs_never_run_more_than_three_at_once() -> None:
    async def scenario() -> None:
        app = _app_with_submissions(20)
        runner = ControlledRunner()
        async with app.create_job_service(concurrency_limit=3, queue_limit=17, runner=runner) as service:
            jobs = [service.submit(f"job-sub-{i}", "length") for i in range(20)]
            assert all(job.status == "pending" for job in jobs)
            for offset in range(0, 20, 3):
                group = jobs[offset : offset + 3]
                started = [await asyncio.wait_for(runner.started.get(), 2) for _ in group]
                assert started == [job.submission_id for job in group]
                assert runner.active == len(group) and runner.started.empty()
                for submission_id in started:
                    runner.gates[submission_id].set()
            done = await asyncio.gather(*(service.wait(job.job_id) for job in jobs))
            assert all(job.status == "succeeded" for job in done)
            assert all(service.get_report(job.job_id) is not None for job in done)
        assert runner.peak == 3 and runner.active == 0

    asyncio.run(scenario())


def test_full_queue_refuses_work_and_cancelling_pending_frees_capacity() -> None:
    async def scenario() -> None:
        app = _app_with_submissions(3)
        runner = ControlledRunner()
        async with app.create_job_service(concurrency_limit=1, queue_limit=1, runner=runner) as service:
            running = service.submit("job-sub-0", "length")
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-0"
            waiting = service.submit("job-sub-1", "length")
            before = app.repository.get("job-sub-2")
            with pytest.raises(JobQueueFull):
                service.submit("job-sub-2", "length")
            assert before is not None and app.repository.get("job-sub-2") == before

            cancelled = service.cancel(waiting.job_id)
            assert cancelled is not None and cancelled.status == "cancelled" and cancelled.started_at is None
            assert await service.wait(waiting.job_id) == cancelled
            next_job = service.submit("job-sub-2", "length")
            runner.gates[running.submission_id].set()
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-2"
            runner.gates[next_job.submission_id].set()
            assert (await service.wait(next_job.job_id)).status == "succeeded"
            assert "job-sub-1" not in runner.gates

    asyncio.run(scenario())


def test_timeout_of_hanging_runner_releases_slot_without_a_report() -> None:
    async def scenario() -> None:
        app = _app_with_submissions(2)
        runner = ControlledRunner()
        async with app.create_job_service(
            concurrency_limit=1, queue_limit=0, timeout_seconds=0.1, runner=runner,
        ) as service:
            hanging = service.submit("job-sub-0", "length")
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-0"
            running = service.get(hanging.job_id)
            assert running is not None and running.status == "running" and running.started_at is not None
            with pytest.raises(JobQueueFull):
                service.submit("job-sub-1", "length")
            finished = await asyncio.wait_for(service.wait(hanging.job_id), 2)
            assert finished.status == "timed_out" and finished.finished_at and finished.error
            assert runner.active == 0 and service.get_report(hanging.job_id) is None
            another = service.submit("job-sub-1", "length")
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-1"
            runner.gates[another.submission_id].set()
            assert (await service.wait(another.job_id)).status == "succeeded"

    asyncio.run(scenario())


def test_error_is_collected_and_shutdown_cancels_running_and_pending_jobs() -> None:
    async def scenario() -> None:
        app = _app_with_submissions(4)
        runner = ControlledRunner(fails={"job-sub-0"})
        stopped_jobs: list[AnalysisJob] = []
        async with app.create_job_service(concurrency_limit=1, queue_limit=3, runner=runner) as service:
            failed = service.submit("job-sub-0", "length")
            success = service.submit("job-sub-1", "length")
            stopped_jobs.extend(service.submit(f"job-sub-{i}", "length") for i in (2, 3))
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-0"
            runner.gates[failed.submission_id].set()
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-1"
            runner.gates[success.submission_id].set()
            assert await asyncio.wait_for(runner.started.get(), 2) == "job-sub-2"
            failure = await service.wait(failed.job_id)
            assert failure.status == "failed" and failure.error == "RuntimeError: управляемая ошибка анализатора"
            assert service.get_report(failed.job_id) is None
            assert service.get_report(success.job_id) is not None
        running, waiting = [await service.wait(job.job_id) for job in stopped_jobs]
        assert running.status == waiting.status == "cancelled"
        assert running.started_at is not None and waiting.started_at is None
        assert runner.active == 0 and "job-sub-3" not in runner.gates
        assert len(app.repository) == 4
        with pytest.raises(JobServiceClosed):
            service.submit("job-sub-0", "length")

    asyncio.run(scenario())


class BlockingAnalyzer(LengthAnalyzer):
    analyzer_id = "blocking"

    def __init__(self, started: ProcessEvent, release: ProcessEvent) -> None:
        self.started = started
        self.release = release

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        self.started.set()
        self.release.wait()
        return super().analyze(submission, context)


def test_process_runner_completes_and_explicit_cancel_reaps_the_child() -> None:
    async def scenario() -> None:
        spawn = get_context("spawn")
        started, release = spawn.Event(), spawn.Event()
        app = _app_with_submissions(2)
        app.registry.register("blocking", partial(BlockingAnalyzer, started, release))
        existing = {child.pid for child in active_children()}
        async with app.create_job_service(concurrency_limit=1, queue_limit=1, timeout_seconds=8) as service:
            waiting = service.submit("job-sub-0", "blocking")
            done = service.submit("job-sub-1", "length")
            assert await asyncio.to_thread(started.wait, 5)
            assert {child.pid for child in active_children()} - existing
            cancelled = service.cancel(waiting.job_id)
            assert cancelled is not None and cancelled.status == "cancelled"
            assert (await asyncio.wait_for(service.wait(waiting.job_id), 5)).status == "cancelled"
            finished = await asyncio.wait_for(service.wait(done.job_id), 5)
            assert finished.status == "succeeded"
            assert service.get_report(waiting.job_id) is None
            report = service.get_report(done.job_id)
            assert report is not None and report.submission_hash == finished.submission_hash
        assert {child.pid for child in active_children()} == existing

    asyncio.run(scenario())
