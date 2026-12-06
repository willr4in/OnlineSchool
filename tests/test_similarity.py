import json
from dataclasses import replace
from itertools import chain
from pathlib import Path

import pytest

from school_lab.adapters.sources import JSONLSource, load_assignments
from school_lab.app import build_application
from school_lab.cli import main
from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.similarity import token_features, token_similarity
from school_lab.domain.validation import parse_submission
from school_lab.services.similarity import SimilarityService
from school_lab.services.token_index import INDEX_VERSION

TEMPLATE = "from typing import Iterable\n"


def test_jaccard_keeps_names_and_ignores_formatting_and_comments() -> None:
    original = token_features("total = count + 1\nreturn_value = total\n", "")
    formatted = token_features("total=count+1 # comment\n\nreturn_value=total\n", "")
    renamed = token_features("value = count + 1\nreturn_value = value\n", "")
    independent = token_features("import random\nrandom.seed(5)\n", "")
    assert token_similarity(original, formatted) == 1.0
    score = token_similarity(original, renamed)
    assert score is not None and 0 < score < 1
    assert token_similarity(renamed, original) == score
    assert token_similarity(original, independent) == 0.0


@pytest.mark.parametrize("code", ["", "# only a comment", TEMPLATE, "pass\nx = 0\npass\n"])
def test_empty_grams_have_no_score(code: str) -> None:
    template = "x = 0\n" if code.startswith("pass") else TEMPLATE
    features = token_features(code, template)
    assert features.issue == "insufficient_tokens"
    assert token_similarity(features, features) is None
    assert token_similarity(features, token_features("x = 1", "")) == 0.0


@pytest.mark.parametrize("code", ["def broken()\n    pass", "text = '''", "value = \x00"])
def test_invalid_python_has_no_score_against_valid_code(code: str) -> None:
    invalid = token_features(code, "")
    assert invalid.issue == "invalid_code"
    assert token_similarity(invalid, token_features("x = 1", "")) is None


def test_template_evidence_is_separate_and_top_matches_filter_by_assignment_and_student(
    raw_submission: dict[str, object], data_dir: Path,
) -> None:
    assignments = load_assignments(data_dir / "assignments.json")
    code = TEMPLATE + "\nhandle = len(items)\n"
    query = replace(parse_submission(raw_submission), code=code)
    second = replace(query, submission_id="second", student_id="student-b", code="# comment\r\n" + code)
    tied = replace(query, submission_id="tied", student_id="student-c")
    old_version = replace(query, submission_id="version")
    other_assignment = replace(query, submission_id="other", student_id="student-d", assignment_id="assignment-02")
    invalid = replace(query, submission_id="invalid", student_id="student-e", code="def broken():")
    candidates = iter((query, tied, other_assignment, old_version, invalid, second))
    result = SimilarityService().top_matches(query, assignments[query.assignment_id], candidates, k=2)
    assert result.compared_count == 3
    assert result.same_student_versions == ("version",)
    assert [match.candidate_id for match in result.matches] == ["second", "tied"]
    first = result.matches[0]
    assert first.score == 1.0
    assert [item.start_line for item in result.template_evidence] == [1]
    assert [item.start_line for item in first.candidate_template_evidence] == [2]
    assert [(item.submission_id, item.start_line, item.end_line) for item in first.evidence] == [
        (query.submission_id, 3, 3), ("second", 4, 4),
    ]


def test_cache_changes_with_submission_and_template(raw_submission: dict[str, object], data_dir: Path) -> None:
    original = replace(parse_submission(raw_submission), code=TEMPLATE)
    second = replace(original, submission_id="second", student_id="student-b")
    assignment = load_assignments(data_dir / "assignments.json")[original.assignment_id]
    service = SimilarityService()
    before = service.top_matches(original, assignment, [second], k=1)
    assert before.matches[0].score is None
    assert not before.matches[0].evidence
    assert before.template_evidence and before.matches[0].candidate_template_evidence
    new_template = service.top_matches(original, replace(assignment, allowed_template=""), [second], k=1)
    assert new_template.matches[0].score == 1.0
    assert new_template.config_hash != before.config_hash
    new_candidate = replace(second, code=TEMPLATE + "value = 1\n")
    changed = service.top_matches(original, assignment, [new_candidate], k=1)
    assert changed.config_hash == before.config_hash
    assert changed.matches[0].score == 0.0


def test_index_filters_candidates_but_keeps_exact_score_and_evidence(
    raw_submission: dict[str, object], data_dir: Path,
) -> None:
    query = replace(parse_submission(raw_submission), code=TEMPLATE + "answer = number + 17\n")
    exact = replace(query, submission_id="exact", student_id="student-b")
    unrelated = replace(query, submission_id="unrelated", student_id="student-c", code="import random\nrandom.seed(5)")
    version = replace(query, submission_id="old-version")
    other_assignment = replace(exact, submission_id="other", assignment_id="assignment-02")
    assignment = load_assignments(data_dir / "assignments.json")[query.assignment_id]
    service = SimilarityService()
    corpus = [query, exact, unrelated, version, other_assignment]
    index = service.build_index(assignment, corpus)
    full = service.top_matches(query, assignment, corpus, k=5, review_threshold=1.0)
    indexed = service.top_matches(query, assignment, (), k=5, index=index, review_threshold=1.0)

    assert indexed.index_version == INDEX_VERSION
    assert indexed.compared_count == 1 and full.compared_count == 2
    assert indexed.same_student_versions == ("old-version",)
    assert indexed.matches == full.matches[:1]
    assert indexed.matches[0].candidate_id == "exact"
    assert indexed.matches[0].score == 1.0 and indexed.matches[0].review_required
    assert not full.matches[1].review_required
    with pytest.raises(AnalysisFailure, match="конфигурации"):
        service.top_matches(query, replace(assignment, allowed_template=""), (), k=5, index=index)


def test_corpus_families_provenance_and_pair_labels(data_dir: Path) -> None:
    assignments = load_assignments(data_dir / "assignments.json")
    app = build_application(assignments)
    directory = data_dir / "lab2"
    summary = app.import_from(JSONLSource(directory / "submissions.jsonl"))
    assert len(summary.accepted) >= 30
    assert not summary.errors and not summary.duplicate

    manifest = [json.loads(line) for line in (directory / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    by_id = {row["submission_id"]: row for row in manifest}
    assert len(by_id) == len(manifest) == len(summary.accepted)
    assert set(by_id) == set(summary.accepted)
    family_splits: dict[str, str] = {}
    code_splits: dict[str, str] = {}
    for row in manifest:
        submission = app.repository.get(row["submission_id"])
        assert submission is not None and submission.assignment_id == row["assignment_id"]
        assert row["source"]
        assert family_splits.setdefault(row["family_id"], row["split"]) == row["split"]
        assert code_splits.setdefault(submission.code, row["split"]) == row["split"]
        if parent_id := row["parent_submission_id"]:
            parent = by_id[parent_id]
            assert parent["origin"] == "original" and parent["family_id"] == row["family_id"]
            assert parent["split"] == row["split"]

    pairs = [json.loads(line) for line in (directory / "pairs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(pairs) >= 40 and sum(pair["template_only"] for pair in pairs) >= 5
    assert len({tuple(sorted((pair["left_id"], pair["right_id"]))) for pair in pairs}) == len(pairs)
    classes: dict[str, set[bool]] = {}
    for pair in pairs:
        left_meta, right_meta = by_id[pair["left_id"]], by_id[pair["right_id"]]
        assert left_meta["assignment_id"] == right_meta["assignment_id"] == pair["assignment_id"]
        assert left_meta["split"] == right_meta["split"] == pair["split"]
        assert pair["derivation_relation"] == (left_meta["family_id"] == right_meta["family_id"])
        classes.setdefault(pair["split"], set()).add(pair["derivation_relation"])
        left, right = app.repository.get(pair["left_id"]), app.repository.get(pair["right_id"])
        assert left is not None and right is not None and left.student_id != right.student_id
        template = assignments[left.assignment_id].allowed_template
        left_features, right_features = token_features(left.code, template), token_features(right.code, template)
        assert left_features.issue is None and right_features.issue is None
        if pair["template_only"]:
            assert not pair["derivation_relation"] and left_features.template and right_features.template
    assert classes == {"tuning": {False, True}, "evaluation": {False, True}}


def test_cli_compare_reports_top_k_and_existing_evidence_lines(
    data_dir: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([
        "compare", str(data_dir / "submissions.jsonl"), "--assignments", str(data_dir / "assignments.json"),
        "--submission-id", "sub-001", "--top-k", "10",
    ]) == 0
    report = json.loads(capsys.readouterr().out)["comparison"]
    assert report["same_student_versions"] == ["sub-012"]
    assert report["matches"][0]["candidate_id"] == "sub-002"
    assert report["matches"][0]["score"] == 1.0
    assert report["matches"][-1]["candidate_issue"] == "invalid_code"
    assert report["matches"][-1]["score"] is None
    rows = (json.loads(row) for row in (data_dir / "submissions.jsonl").read_text(encoding="utf-8").splitlines())
    line_counts = {row["submission_id"]: len(row["code"].splitlines()) for row in rows}
    for item in chain(
        report["template_evidence"],
        *(match["evidence"] + match["candidate_template_evidence"] for match in report["matches"]),
    ):
        assert 1 <= item["start_line"] <= item["end_line"] <= line_counts[item["submission_id"]]


def test_cli_compare_index_and_review_threshold(data_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    arguments = [
        "compare", str(data_dir / "submissions.jsonl"), "--assignments", str(data_dir / "assignments.json"),
        "--submission-id", "sub-001", "--top-k", "3", "--index",
    ]
    assert main([*arguments, "--threshold", "0.95"]) == 0
    report = json.loads(capsys.readouterr().out)["comparison"]
    assert report["index_version"] == INDEX_VERSION
    assert report["report_version"] == "2"
    assert report["review_threshold"] == 0.95
    assert report["matches"][0]["review_required"] is True
    assert main([*arguments, "--threshold", "nan"]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "invalid_threshold"
