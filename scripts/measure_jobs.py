"""Сравнение времени, пропускной способности и ошибок исполнителя."""

import argparse
import asyncio
import json
import platform
from functools import partial
from itertools import cycle, islice
from pathlib import Path
from statistics import median
from time import perf_counter

from school_lab.adapters.analyzers import LengthAnalyzer
from school_lab.adapters.process_analysis import run_in_process
from school_lab.adapters.sources import JSONLSource, load_assignments
from school_lab.app import Application, build_application
from school_lab.domain.analysis import AnalysisContext
from school_lab.domain.models import AnalysisReport, Submission
from school_lab.services.analysis import AnalysisWork
from school_lab.services.jobs import AnalysisRunner

DATA = Path(__file__).resolve().parents[1] / "data"


class CpuSampleAnalyzer(LengthAnalyzer):
    analyzer_id = "cpu-sample"

    def __init__(self, rounds: int) -> None:
        self.rounds = rounds

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        value = len(submission.code)
        for _ in range(self.rounds):
            value = (value * 1_664_525 + 1_013_904_223) & 0xFFFFFFFF
        return super().analyze(submission, context)


async def run_in_thread(work: AnalysisWork) -> AnalysisReport:
    return await asyncio.to_thread(work.run)


async def measure(
    app: Application,
    ids: list[str],
    runner: AnalysisRunner,
    concurrency: int,
    repeats: int,
) -> dict[str, int | float | list[int]]:
    durations = []
    errors = []
    for _ in range(repeats):
        start = perf_counter()
        async with app.create_job_service(
            concurrency_limit=concurrency, queue_limit=len(ids), timeout_seconds=30, runner=runner,
        ) as service:
            jobs = [service.submit(submission_id, "cpu-sample") for submission_id in ids]
            finished = await asyncio.gather(*(service.wait(job.job_id) for job in jobs))
        durations.append(perf_counter() - start)
        errors.append(sum(job.status != "succeeded" for job in finished))
    return {
        "concurrency_limit": concurrency,
        "median_wall_seconds": median(durations),
        "median_throughput_jobs_per_second": median(
            (len(ids) - failed) / duration for duration, failed in zip(durations, errors, strict=True)
        ),
        "errors_per_run": errors,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--rounds", type=int, default=600_000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if min(args.jobs, args.concurrency, args.rounds, args.repeats) < 1:
        parser.error("Все параметры должны быть положительными")

    app = build_application(
        load_assignments(DATA / "assignments.json"),
        extra_analyzers={"cpu-sample": partial(CpuSampleAnalyzer, args.rounds)},
    )
    imported = app.import_from(JSONLSource(DATA / "submissions.jsonl"))
    if imported.errors or not imported.accepted:
        raise RuntimeError("Учебный корпус не загружен")
    ids = list(islice(cycle(imported.accepted), args.jobs))
    results = {}
    for name, runner, concurrency in (
        ("process_sequential", run_in_process, 1),
        ("process_concurrent", run_in_process, args.concurrency),
        ("thread_comparison", run_in_thread, args.concurrency),
    ):
        results[name] = await measure(app, ids, runner, concurrency, args.repeats)
    print(json.dumps({
        "python": platform.python_version(),
        "platform": platform.platform(),
        "jobs_per_run": args.jobs,
        "cpu_rounds_per_job": args.rounds,
        "repeats": args.repeats,
        "results": results,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
