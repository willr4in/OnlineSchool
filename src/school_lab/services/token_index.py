"""Индекс токенов для одного задания и одной конфигурации признаков."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from heapq import nsmallest

from school_lab.domain.models import Submission
from school_lab.domain.similarity import TokenFeatures

INDEX_VERSION = "1.0"
QUERY_TOKEN_LIMIT = 3


@dataclass(frozen=True, slots=True)
class IndexedSubmission:
    submission: Submission
    features: TokenFeatures


def _tokens(features: TokenFeatures) -> set[str]:
    return {token for gram in features.positions for token in gram}


class TokenIndex:
    def __init__(self, assignment_id: str, config_hash: str, rows: Iterable[IndexedSubmission]) -> None:
        self.assignment_id = assignment_id
        self.config_hash = config_hash
        self._rows: dict[str, IndexedSubmission] = {}
        self._postings: dict[str, set[str]] = defaultdict(set)
        self._student_ids: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            submission = row.submission
            self._rows[submission.submission_id] = row
            self._student_ids[submission.student_id].append(submission.submission_id)
            for token in _tokens(row.features):
                self._postings[token].add(submission.submission_id)

    def candidate_ids(self, features: TokenFeatures) -> set[str]:
        tokens = (token for token in _tokens(features) if token in self._postings)
        rarest = nsmallest(QUERY_TOKEN_LIMIT, tokens, key=lambda token: (len(self._postings[token]), token))
        return {submission_id for token in rarest for submission_id in self._postings[token]}

    def candidates(self, features: TokenFeatures) -> Iterable[IndexedSubmission]:
        return (self._rows[submission_id] for submission_id in self.candidate_ids(features))

    def student_versions(self, submission: Submission) -> Iterable[str]:
        return (
            submission_id for submission_id in self._student_ids.get(submission.student_id, ())
            if submission_id != submission.submission_id
        )
