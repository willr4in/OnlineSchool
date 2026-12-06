"""Замеры потокового импорта и одного запроса top-k на синтетических данных."""

import argparse
import json
import platform
import random
import tracemalloc
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from school_lab.adapters.sources import JSONLSource, load_assignments
from school_lab.app import build_application
from school_lab.domain.models import Assignment

DATA = Path(__file__).resolve().parents[1] / "data"


def write_corpus(path: Path, size: int, seed: int, assignment: Assignment) -> None:
    rng = random.Random(seed)
    with path.open("w", encoding="utf-8") as handle:
        for i in range(size):
            name = rng.choice(("value", "number", "x", "item"))
            operator = rng.choice(("*", "**"))
            coefficient = rng.randint(1, 200)
            code = (
                f"{assignment.allowed_template}\n"
                "def solve(values: Iterable[int]) -> int:\n"
                f"    return sum({name} {operator} 2 * {coefficient} for {name} in values if {name} >= 0)\n"
            )
            sample = {
                "schema_version": 1,
                "submission_id": f"load-{i}",
                "student_id": f"synthetic-{i}",
                "assignment_id": assignment.assignment_id,
                "submitted_at": "2026-09-10T12:00:00+03:00",
                "text": "Синтетическая запись для нагрузки.",
                "code": code,
                "template_id": "template-01",
                "ai_declaration": {"used": False, "tool": None, "purpose": None, "verified_by_student": False},
            }
            handle.write(json.dumps(sample, ensure_ascii=False) + "\n")


def run(path: Path, assignment: Assignment, k: int) -> int:
    app = build_application({assignment.assignment_id: assignment})
    summary = app.import_from(JSONLSource(path))
    if summary.errors or summary.duplicate:
        raise RuntimeError(f"Ошибка синтетического корпуса: {summary.to_dict()}")
    return app.compare("load-0", k=k).compared_count


def measure(path: Path, assignment: Assignment, k: int, repeats: int) -> dict[str, int | float]:
    times: list[float] = []
    peaks: list[int] = []
    for _ in range(repeats):
        started = perf_counter()
        compared = run(path, assignment, k)
        times.append(perf_counter() - started)
        tracemalloc.start()
        try:
            run(path, assignment, k)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
    return {
        "compared": compared,
        "median_wall_seconds": median(times),
        "median_peak_bytes": median(peaks),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 5000])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()
    if min(args.sizes) <= 0 or args.repeats <= 0 or args.top_k <= 0:
        parser.error("Размеры, число запусков и top-k должны быть положительными")

    assignment = load_assignments(DATA / "assignments.json")["assignment-01"]
    results = []
    with TemporaryDirectory() as directory:
        path = Path(directory) / "load.jsonl"
        for size in args.sizes:
            write_corpus(path, size, args.seed, assignment)
            results.append({"size": size, **measure(path, assignment, args.top_k, args.repeats)})
    print(json.dumps({
        "python": platform.python_version(),
        "platform": platform.platform(),
        "assignment_id": assignment.assignment_id,
        "seed": args.seed,
        "repeats": args.repeats,
        "top_k": args.top_k,
        "strategy": "full_scan",
        "scope": "cold_jsonl_import_and_one_query",
        "results": results,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
