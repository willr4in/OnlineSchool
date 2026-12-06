"""Воспроизводит учебный корпус ЛР 2 без запуска кода сдач."""

import json
import re
from itertools import combinations
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"

GROUPS = (
    ("tuning", "assignment-01", (
        ("squares-loop", "total", """\
def solve(values: Iterable[int]) -> int:
    total = 0
    for value in values:
        if value < 0:
            continue
        total += value * value
    return total
"""),
        ("squares-map", "nonnegative", """\
def solve(values: Iterable[int]) -> int:
    nonnegative = filter(lambda number: number >= 0, values)
    return sum(map(lambda number: number ** 2, nonnegative))
"""),
    )),
    ("evaluation", "assignment-01", (
        ("squares-list", "squares", """\
def solve(values: Iterable[int]) -> int:
    squares = [number * number for number in values if 0 <= number]
    return sum(squares)
"""),
        ("squares-reduce", "accumulate", """\
def solve(values: Iterable[int]) -> int:
    from functools import reduce

    def accumulate(total: int, number: int) -> int:
        return total if number < 0 else total + number * number

    return reduce(accumulate, values, 0)
"""),
    )),
    ("tuning", "assignment-02", (
        ("words-set", "unique", """\
    unique = set(text.split())
    return len(unique)
"""),
        ("words-sort", "ordered", """\
    ordered = sorted(text.split())
    return int(bool(ordered)) + sum(a != b for a, b in zip(ordered, ordered[1:]))
"""),
    )),
    ("evaluation", "assignment-02", (
        ("words-counter", "counts", """\
    counts = Counter(text.split())
    return len(counts)
"""),
        ("words-dict", "seen", """\
    seen: dict[str, None] = {}
    for word in text.split():
        seen.setdefault(word, None)
    return len(seen)
"""),
    )),
)


def variants(template: str, body: str, local_name: str, *, format_template: bool) -> dict[str, str]:
    original = template + ("\n" if body.startswith("def ") else "") + body
    first_line, _, rest = original.partition("\n")
    formatted = (
        first_line + "  # Учебный пример\n\n" + rest
        if format_template
        else original.replace("\n    return", "\n\n    # Учебный пример\n    return", 1)
    )
    return {
        "original": original,
        "exact_copy": original,
        "formatting": formatted,
        "rename": re.sub(rf"\b{local_name}\b", "answer_data", original),
    }


def public_examples() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    source = DATA / "submissions.jsonl"
    with source.open(encoding="utf-8") as handle:
        submissions = [json.loads(line) for line in handle]
    # Публичные случаи годятся для демонстрации, их происхождение не используется как разметка пар.
    manifest = [
        {
            "submission_id": row["submission_id"],
            "assignment_id": row["assignment_id"],
            "family_id": "colab-public",
            "split": "tuning",
            "origin": "colab_public",
            "source": "data/submissions.jsonl",
            "parent_submission_id": None,
        }
        for row in submissions
    ]
    return submissions, manifest


def write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> None:
    from school_lab.adapters.sources import load_assignments
    from school_lab.domain.templates import template_ranges

    assignments = load_assignments(DATA / "assignments.json")
    submissions, manifest = public_examples()
    pairs: list[dict[str, object]] = []
    for split, assignment_id, families in GROUPS:
        template = assignments[assignment_id].allowed_template
        group: list[list[tuple[str, bool]]] = []
        for index, (family_id, local_name, body) in enumerate(families):
            family: list[tuple[str, bool]] = []
            root_id = f"{family_id}-original"
            for kind, code in variants(template, body, local_name, format_template=index == 1).items():
                submission_id = f"{family_id}-{kind}"
                submissions.append({
                    "schema_version": 1,
                    "submission_id": submission_id,
                    "student_id": f"synthetic-{submission_id}",
                    "assignment_id": assignment_id,
                    "submitted_at": "2026-09-10T12:00:00+03:00",
                    "text": "Синтетическое учебное решение.",
                    "code": code,
                    "template_id": "template-01" if assignment_id == "assignment-01" else "template-02",
                    "ai_declaration": {
                        "used": True,
                        "tool": "Учебный ассистент",
                        "purpose": "Подготовка синтетического корпуса",
                        "verified_by_student": False,
                    },
                })
                manifest.append({
                    "submission_id": submission_id,
                    "assignment_id": assignment_id,
                    "family_id": family_id,
                    "split": split,
                    "origin": kind,
                    "source": "scripts/build_similarity_corpus.py",
                    "parent_submission_id": None if kind == "original" else root_id,
                })
                family.append((submission_id, bool(template_ranges(code, template))))
            group.append(family)

        relations = [(left, right, True) for family in group for left, right in combinations(family, 2)]
        for i, j in ((0, 0), (0, 1), (0, 2), (1, 3), (2, 0), (2, 2), (3, 1), (3, 3)):
            relations.append((group[0][i], group[1][j], False))
        for (left_id, left_template), (right_id, right_template), derived in relations:
            pairs.append({
                "left_id": left_id,
                "right_id": right_id,
                "assignment_id": assignment_id,
                "split": split,
                "derivation_relation": derived,
                "template_only": not derived and left_template and right_template,
            })

    directory = DATA / "lab2"
    directory.mkdir(exist_ok=True)
    write_jsonl(directory / "submissions.jsonl", submissions)
    write_jsonl(directory / "manifest.jsonl", manifest)
    write_jsonl(directory / "pairs.jsonl", pairs)


if __name__ == "__main__":
    main()
