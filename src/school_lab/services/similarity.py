"""Сравнение сдач через доменный метод без привязки к хранилищу и API."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from heapq import nsmallest

from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.hashing import stable_hash, submission_hash
from school_lab.domain.models import Assignment, Evidence, Submission
from school_lab.domain.similarity import (
    ANALYZER_VERSION,
    GRAM_SIZE,
    FeatureIssue,
    TokenFeatures,
    matching_evidence,
    token_features,
    token_similarity,
)


@dataclass(frozen=True, slots=True)
class SimilarityMatch:
    candidate_id: str
    score: float | None
    candidate_issue: FeatureIssue | None
    evidence: tuple[Evidence, ...]
    candidate_template_evidence: tuple[Evidence, ...]


@dataclass(frozen=True, slots=True)
class SimilarityReport:
    submission_id: str
    assignment_id: str
    analyzer_version: str
    config_hash: str
    submission_issue: FeatureIssue | None
    template_evidence: tuple[Evidence, ...]
    compared_count: int
    same_student_versions: tuple[str, ...]
    matches: tuple[SimilarityMatch, ...]


class SimilarityService:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], TokenFeatures] = {}

    def _features(self, submission: Submission, assignment: Assignment, config_hash: str) -> TokenFeatures:
        key = (submission_hash(submission), config_hash)
        if key not in self._cache:
            self._cache[key] = token_features(submission.code, assignment.allowed_template)
        return self._cache[key]

    def top_matches(
        self, submission: Submission, assignment: Assignment, candidates: Iterable[Submission], *, k: int,
    ) -> SimilarityReport:
        if k <= 0:
            raise ValueError("k должно быть положительным")
        if submission.assignment_id != assignment.assignment_id:
            raise AnalysisFailure("Контекст относится к другому заданию")

        config_hash = similarity_config_hash(assignment)
        query = self._features(submission, assignment, config_hash)
        compared_count = 0
        same_student_versions: list[str] = []

        def scores() -> Iterator[tuple[str, float | None, TokenFeatures]]:
            nonlocal compared_count
            for candidate in candidates:
                if candidate.assignment_id != assignment.assignment_id:
                    continue
                if candidate.submission_id == submission.submission_id:
                    continue
                if candidate.student_id == submission.student_id:
                    same_student_versions.append(candidate.submission_id)
                    continue
                compared_count += 1
                features = self._features(candidate, assignment, config_hash)
                yield candidate.submission_id, token_similarity(query, features), features

        ranked = nsmallest(
            k, scores(), key=lambda row: (row[1] is None, -(row[1] or 0.0), row[0]),
        )
        return SimilarityReport(
            submission.submission_id,
            assignment.assignment_id,
            ANALYZER_VERSION,
            config_hash,
            query.issue,
            _template_evidence(submission.submission_id, query),
            compared_count,
            tuple(sorted(same_student_versions)),
            tuple(
                _match(submission.submission_id, query, candidate_id, score, features)
                for candidate_id, score, features in ranked
            ),
        )


def similarity_config_hash(assignment: Assignment) -> str:
    return stable_hash({
        "analyzer_version": ANALYZER_VERSION,
        "gram_size": GRAM_SIZE,
        "allowed_template": assignment.allowed_template,
    })


def _template_evidence(submission_id: str, features: TokenFeatures) -> tuple[Evidence, ...]:
    return tuple(Evidence(submission_id, "code", start, end) for start, end in features.template)


def _match(
    submission_id: str, query: TokenFeatures, candidate_id: str, score: float | None, candidate: TokenFeatures,
) -> SimilarityMatch:
    shared = query.positions.keys() & candidate.positions.keys()
    evidence = matching_evidence(submission_id, query, shared) + matching_evidence(candidate_id, candidate, shared)
    return SimilarityMatch(candidate_id, score, candidate.issue, evidence, _template_evidence(candidate_id, candidate))
