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
    needs_review,
    token_features,
    token_similarity,
)
from school_lab.services.token_index import INDEX_VERSION, IndexedSubmission, TokenIndex


@dataclass(frozen=True, slots=True)
class SimilarityMatch:
    candidate_id: str
    score: float | None
    candidate_issue: FeatureIssue | None
    evidence: tuple[Evidence, ...]
    candidate_template_evidence: tuple[Evidence, ...]
    review_required: bool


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
    index_version: str | None
    review_threshold: float | None
    report_version: str = "2"


class SimilarityService:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], TokenFeatures] = {}

    def features(self, submission: Submission, assignment: Assignment) -> TokenFeatures:
        return self._features(submission, assignment, similarity_config_hash(assignment))

    def _features(self, submission: Submission, assignment: Assignment, config_hash: str) -> TokenFeatures:
        key = (submission_hash(submission), config_hash)
        if key not in self._cache:
            self._cache[key] = token_features(submission.code, assignment.allowed_template)
        return self._cache[key]

    def build_index(self, assignment: Assignment, submissions: Iterable[Submission]) -> TokenIndex:
        config_hash = similarity_config_hash(assignment)
        rows = (
            IndexedSubmission(submission, self._features(submission, assignment, config_hash))
            for submission in submissions if submission.assignment_id == assignment.assignment_id
        )
        return TokenIndex(assignment.assignment_id, config_hash, rows)

    def top_matches(
        self,
        submission: Submission,
        assignment: Assignment,
        candidates: Iterable[Submission],
        *,
        k: int,
        index: TokenIndex | None = None,
        review_threshold: float | None = None,
    ) -> SimilarityReport:
        if k <= 0:
            raise ValueError("k должно быть положительным")
        if submission.assignment_id != assignment.assignment_id:
            raise AnalysisFailure("Контекст относится к другому заданию")
        if review_threshold is not None and not 0 <= review_threshold <= 1:
            raise ValueError("Порог ручной проверки должен быть от 0 до 1")

        config_hash = similarity_config_hash(assignment)
        if index is not None and (index.assignment_id != assignment.assignment_id or index.config_hash != config_hash):
            raise AnalysisFailure("Индекс построен для другого задания или конфигурации")
        query = self._features(submission, assignment, config_hash)
        compared_count = 0
        same_student_versions = list(index.student_versions(submission)) if index is not None else []

        def scan() -> Iterator[IndexedSubmission]:
            for candidate in candidates:
                if candidate.assignment_id != assignment.assignment_id:
                    continue
                if candidate.submission_id == submission.submission_id:
                    continue
                if candidate.student_id == submission.student_id:
                    same_student_versions.append(candidate.submission_id)
                    continue
                yield IndexedSubmission(candidate, self._features(candidate, assignment, config_hash))

        def scores() -> Iterator[tuple[str, float | None, TokenFeatures]]:
            nonlocal compared_count
            rows = index.candidates(query) if index is not None else scan()
            for row in rows:
                candidate, features = row.submission, row.features
                if candidate.student_id == submission.student_id or candidate.submission_id == submission.submission_id:
                    continue
                compared_count += 1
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
                _match(submission.submission_id, query, candidate_id, score, features, review_threshold)
                for candidate_id, score, features in ranked
            ),
            INDEX_VERSION if index is not None else None,
            review_threshold,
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
    submission_id: str,
    query: TokenFeatures,
    candidate_id: str,
    score: float | None,
    candidate: TokenFeatures,
    review_threshold: float | None,
) -> SimilarityMatch:
    shared = query.positions.keys() & candidate.positions.keys()
    evidence = matching_evidence(submission_id, query, shared) + matching_evidence(candidate_id, candidate, shared)
    review_required = needs_review(score, review_threshold)
    return SimilarityMatch(
        candidate_id, score, candidate.issue, evidence, _template_evidence(candidate_id, candidate), review_required,
    )
