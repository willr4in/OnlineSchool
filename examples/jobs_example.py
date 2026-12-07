import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from school_lab.adapters.sources import JSONLSource, load_assignments
from school_lab.app import build_application

DATA = Path(__file__).resolve().parents[1] / "data"


async def main() -> None:
    app = build_application(load_assignments(DATA / "assignments.json"))
    app.import_from(JSONLSource(DATA / "submissions.jsonl"))
    async with app.create_job_service(concurrency_limit=1, queue_limit=1) as service:
        first = service.submit("sub-001", "length")
        second = service.submit("sub-002", "template")
        print(f"{first.submission_id}: {first.status}")
        service.cancel(second.job_id)
        result = await service.wait(first.job_id)
        print(json.dumps(asdict(result), ensure_ascii=False))
        report = service.get_report(first.job_id)
        if report is not None:
            print(report.findings[0].explanation)
        cancelled = service.get(second.job_id)
        if cancelled is not None:
            print(f"{cancelled.submission_id}: {cancelled.status}")


if __name__ == "__main__":
    asyncio.run(main())
