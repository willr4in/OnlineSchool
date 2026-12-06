"""Замеры потокового импорта и одного запроса top-k на синтетических данных."""

import argparse
import json
import platform
import random
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from school_lab.adapters.sources import JSONLSource, load_assignments
from school_lab.app import Application, build_application
from school_lab.domain.models import Assignment
from school_lab.services.similarity import SimilarityReport, similarity_config_hash
from school_lab.services.token_index import INDEX_VERSION, QUERY_TOKEN_LIMIT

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


def load_application(path: Path, assignment: Assignment) -> Application:
    app = build_application({assignment.assignment_id: assignment})
    summary = app.import_from(JSONLSource(path))
    if summary.errors or summary.duplicate:
        raise RuntimeError(f"Ошибка синтетического корпуса: {summary.to_dict()}")
    return app


def measure(
    run: Callable[[], SimilarityReport], repeats: int, *, memory: bool,
) -> tuple[SimilarityReport, dict[str, int | float]]:
    times: list[float] = []
    peaks: list[int] = []
    for _ in range(repeats):
        started = perf_counter()
        report = run()
        times.append(perf_counter() - started)
        if memory:
            tracemalloc.start()
            try:
                run()
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
    result: dict[str, int | float] = {
        "compared": report.compared_count,
        "median_wall_seconds": median(times),
    }
    if peaks:
        result["median_peak_bytes"] = median(peaks)
    return report, result


def compare_strategies(path: Path, assignment: Assignment, k: int, repeats: int) -> dict[str, object]:
    _, cold_full = measure(lambda: load_application(path, assignment).compare("load-0", k=k), repeats, memory=True)
    _, cold_index = measure(
        lambda: load_application(path, assignment).compare("load-0", k=k, use_index=True), repeats, memory=True,
    )
    app = load_application(path, assignment)
    query = app.repository.get("load-0")
    assert query is not None
    service = app.similarity_service
    index = service.build_index(assignment, app.repository)
    reference, warm_full = measure(lambda: app.compare("load-0", k=k), repeats, memory=False)
    found, warm_index = measure(
        lambda: service.top_matches(query, assignment, (), k=k, index=index), repeats, memory=False,
    )
    expected_ids = {match.candidate_id for match in reference.matches}
    found_ids = {match.candidate_id for match in found.matches}
    retained = len(expected_ids & found_ids)
    return {
        "cold": {"full_scan": cold_full, "token_index": cold_index},
        "warm": {"full_scan": warm_full, "token_index": warm_index},
        "candidate_recall": retained / len(expected_ids) if expected_ids else None,
        "retained_candidates": retained,
        "reference_candidates": len(expected_ids),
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
            results.append({"size": size, **compare_strategies(path, assignment, args.top_k, args.repeats)})
    print(json.dumps({
        "python": platform.python_version(),
        "platform": platform.platform(),
        "assignment_id": assignment.assignment_id,
        "seed": args.seed,
        "repeats": args.repeats,
        "top_k": args.top_k,
        "index_version": INDEX_VERSION,
        "query_token_limit": QUERY_TOKEN_LIMIT,
        "config_hash": similarity_config_hash(assignment),
        "cold_scope": "new_application_import_and_one_query_including_index_build",
        "warm_scope": "one_query_with_cached_features_and_prebuilt_index",
        "results": results,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
