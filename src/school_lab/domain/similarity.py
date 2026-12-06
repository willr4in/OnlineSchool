"""Токеновые признаки и Jaccard без исполнения исходного кода."""

import ast
import tokenize
from collections import deque
from collections.abc import Mapping, Set
from dataclasses import dataclass
from io import StringIO
from types import MappingProxyType
from typing import Literal

from school_lab.domain.models import Evidence
from school_lab.domain.templates import template_ranges

ANALYZER_VERSION = "1.0"
GRAM_SIZE = 3
IGNORED_TOKENS = frozenset({
    tokenize.ENCODING, tokenize.ENDMARKER, tokenize.COMMENT, tokenize.NEWLINE,
    tokenize.NL, tokenize.INDENT, tokenize.DEDENT,
})

type LineRange = tuple[int, int]
type Gram = tuple[str, ...]
type FeatureIssue = Literal["invalid_code", "insufficient_tokens"]


@dataclass(frozen=True, slots=True)
class TokenFeatures:
    positions: Mapping[Gram, LineRange]
    template: tuple[LineRange, ...]
    issue: FeatureIssue | None


def token_features(code: str, allowed_template: str) -> TokenFeatures:
    """Хранит первое вхождение каждой 3-граммы в исходных координатах."""
    template = template_ranges(code, allowed_template)
    template_lines = {line for start, end in template for line in range(start, end + 1)}
    positions: dict[Gram, LineRange] = {}
    window: deque[tokenize.TokenInfo] = deque(maxlen=GRAM_SIZE)
    # tokenize и координаты evidence должны одинаково воспринимать окончания строк.
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    try:
        ast.parse(code)
        for token in tokenize.generate_tokens(StringIO(code).readline):
            start = token.start[0]
            end = token.end[0] - int(token.end[0] > start and token.end[1] == 0)
            if any(line in template_lines for line in range(start, end + 1)):
                # Из токенов по разные стороны блока шаблона не создаём новую грамму.
                window.clear()
                continue
            if token.type in IGNORED_TOKENS:
                continue
            window.append(token)
            if len(window) == GRAM_SIZE:
                gram = tuple(part.string for part in window)
                positions.setdefault(gram, (window[0].start[0], end))
    except (SyntaxError, tokenize.TokenError, UnicodeError):
        return TokenFeatures(MappingProxyType({}), template, "invalid_code")
    return TokenFeatures(MappingProxyType(positions), template, None if positions else "insufficient_tokens")


def token_similarity(left: TokenFeatures, right: TokenFeatures) -> float | None:
    if left.issue == "invalid_code" or right.issue == "invalid_code":
        return None
    left_grams, right_grams = left.positions.keys(), right.positions.keys()
    shared = len(left_grams & right_grams)
    union = len(left_grams) + len(right_grams) - shared
    return shared / union if union else None


def needs_review(score: float | None, threshold: float | None) -> bool:
    return score is not None and threshold is not None and score >= threshold


def matching_evidence(submission_id: str, features: TokenFeatures, shared: Set[Gram]) -> tuple[Evidence, ...]:
    ranges: list[LineRange] = []
    for start, end in sorted({features.positions[gram] for gram in shared}):
        if ranges and start <= ranges[-1][1] + 1:
            previous_start, previous_end = ranges[-1]
            ranges[-1] = (previous_start, max(previous_end, end))
        else:
            ranges.append((start, end))
    return tuple(Evidence(submission_id, "code", start, end) for start, end in ranges)
