"""Подбор порога и оценка полного перебора и токенового индекса на учебных парах."""

import argparse
import json
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from pydantic import TypeAdapter

from school_lab.adapters.sources import JSONLSource, load_assignments
from school_lab.app import build_application
from school_lab.domain.models import Submission
from school_lab.domain.similarity import ANALYZER_VERSION, needs_review, token_similarity
from school_lab.services.similarity import similarity_config_hash
from school_lab.services.token_index import INDEX_VERSION, QUERY_TOKEN_LIMIT

DATA = Path(__file__).resolve().parents[1] / "data"


@dataclass(frozen=True, slots=True)
class Pair:
    left_id: str
    right_id: str
    assignment_id: str
    split: str
    derivation_relation: bool
    template_only: bool


@dataclass(frozen=True, slots=True)
class PairScore:
    pair: Pair
    full_scan: float | None
    token_index: float | None


def read_jsonl(path: Path) -> Iterator[dict[str, object]]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{path}: ожидается объект JSON в каждой строке")
            yield row


def metrics(scores: list[tuple[Pair, float | None]], threshold: float) -> dict[str, int | float]:
    tp = fp = tn = fn = undefined = 0
    for pair, score in scores:
        if score is None:
            undefined += 1
        flagged = needs_review(score, threshold)
        if pair.derivation_relation:
            tp += int(flagged)
            fn += int(not flagged)
        else:
            fp += int(flagged)
            tn += int(not flagged)
    return {
        "tp": tp, "fp": fp, "tn": tn, "fn": fn,
        "precision": tp / (tp + fp) if tp + fp else 0.0,
        "recall": tp / (tp + fn) if tp + fn else 0.0,
        "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0,
        "undefined": undefined,
        "undefined_rate": undefined / len(scores),
    }


def evaluate(corpus: Path, assignments_path: Path, k: int) -> dict[str, object]:
    assignments = load_assignments(assignments_path)
    app = build_application(assignments)
    summary = app.import_from(JSONLSource(corpus / "submissions.jsonl"))
    if summary.errors or summary.duplicate:
        raise ValueError(f"Ошибка импорта корпуса: {summary.to_dict()}")

    manifests = {row["submission_id"]: row for row in read_jsonl(corpus / "manifest.jsonl")}
    families: dict[object, object] = {}
    for row in manifests.values():
        if families.setdefault(row["family_id"], row["split"]) != row["split"]:
            raise ValueError(f"Семейство {row['family_id']} есть в обоих наборах")

    pair_adapter = TypeAdapter(Pair)
    pairs = [pair_adapter.validate_python(row) for row in read_jsonl(corpus / "pairs.jsonl")]
    grouped_pairs: dict[tuple[str, str], list[Pair]] = defaultdict(list)
    for pair in pairs:
        left_meta, right_meta = manifests[pair.left_id], manifests[pair.right_id]
        if (
            pair.split not in ("tuning", "evaluation")
            or any(meta["split"] != pair.split or meta["assignment_id"] != pair.assignment_id
                   for meta in (left_meta, right_meta))
            or pair.derivation_relation != (left_meta["family_id"] == right_meta["family_id"])
        ):
            raise ValueError(f"Пара не соответствует манифесту: {pair}")
        grouped_pairs[pair.split, pair.assignment_id].append(pair)

    scored: dict[str, list[PairScore]] = defaultdict(list)
    missed_candidates: dict[str, list[str]] = {}
    retained = reference_count = query_count = 0
    for (split, assignment_id), group in grouped_pairs.items():
        assignment = assignments[assignment_id]
        ids = sorted({submission_id for pair in group for submission_id in (pair.left_id, pair.right_id)})
        rows: dict[str, Submission] = {}
        for submission_id in ids:
            submission = app.repository.get(submission_id)
            if submission is None:
                raise ValueError(f"Отсутствует сдача {submission_id} из списка пар")
            rows[submission_id] = submission
        service = app.similarity_service
        index = service.build_index(assignment, rows.values())
        features = {key: service.features(submission, assignment) for key, submission in rows.items()}
        selected = {submission_id: index.candidate_ids(value) for submission_id, value in features.items()}
        for pair in group:
            if pair.left_id == pair.right_id or rows[pair.left_id].student_id == rows[pair.right_id].student_id:
                raise ValueError(f"Пара должна содержать сдачи разных студентов: {pair}")
            score = token_similarity(features[pair.left_id], features[pair.right_id])
            index_score = score if pair.right_id in selected[pair.left_id] else None
            scored[split].append(PairScore(pair, score, index_score))
        if split == "evaluation":
            for query in rows.values():
                full = service.top_matches(query, assignment, rows.values(), k=k)
                indexed = service.top_matches(query, assignment, (), k=k, index=index)
                reference = {match.candidate_id for match in full.matches}
                found = {match.candidate_id for match in indexed.matches}
                if missing := reference - found:
                    missed_candidates[query.submission_id] = sorted(missing)
                retained += len(reference & found)
                reference_count += len(reference)
                query_count += 1

    tuning = [(row.pair, row.full_scan) for row in scored["tuning"]]
    if not tuning or not scored["evaluation"]:
        raise ValueError("Для эксперимента нужны пары настройки и оценки")
    threshold = max((i / 100 for i in range(101)), key=lambda value: (metrics(tuning, value)["f1"], value))
    results = {
        split: {
            "pair_count": len(rows),
            "full_scan": metrics([(row.pair, row.full_scan) for row in rows], threshold),
            "token_index": metrics([(row.pair, row.token_index) for row in rows], threshold),
            "filtered_out": sum(row.full_scan is not None and row.token_index is None for row in rows),
        }
        for split, rows in scored.items()
    }
    examples = []
    for pair_score in (*scored["evaluation"], *scored["tuning"]):
        pair = pair_score.pair
        expected = pair.derivation_relation
        full_review = needs_review(pair_score.full_scan, threshold)
        indexed_review = needs_review(pair_score.token_index, threshold)
        if (pair.template_only and pair.split == "evaluation") or full_review != expected or indexed_review != expected:
            examples.append({
                **asdict(pair),
                "full_scan": pair_score.full_scan,
                "token_index": pair_score.token_index,
                "full_scan_review_required": full_review,
                "token_index_review_required": indexed_review,
            })
    return {
        "analyzer_version": ANALYZER_VERSION,
        "index_version": INDEX_VERSION,
        "query_token_limit": QUERY_TOKEN_LIMIT,
        "config_hashes": {key: similarity_config_hash(value) for key, value in assignments.items()},
        "review_threshold": threshold,
        "threshold_selection": "max_full_scan_tuning_f1_grid_0.01_tie_highest_threshold",
        "sets": results,
        "candidate_recall": {
            "top_k": k, "queries": query_count, "retained": retained, "reference_count": reference_count,
            "recall": retained / reference_count if reference_count else None,
            "missed_candidates": missed_candidates,
        },
        "examples": examples,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=DATA / "lab2")
    parser.add_argument("--assignments", type=Path, default=DATA / "assignments.json")
    parser.add_argument("--top-k", type=int, default=5)
    args = parser.parse_args()
    if args.top_k <= 0:
        parser.error("top-k должно быть положительным")
    print(json.dumps(evaluate(args.corpus, args.assignments, args.top_k), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
