"""Конфигурация приложения: единственное место, где выбираются конкретные реализации.

Сервисы получают зависимости через конструктор. Глобального изменяемого контейнера
нет: каждый вызов build_application() создаёт независимый набор объектов.
BUILTIN_ANALYZERS — неизменяемая таблица (MappingProxyType), а не глобальный реестр.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal

from school_lab.adapters.analyzers import LengthAnalyzer, TemplateAnalyzer
from school_lab.adapters.api import SubmissionApi
from school_lab.adapters.memory import InMemorySubmissionRepository
from school_lab.adapters.process_analysis import run_in_process
from school_lab.domain.analysis import AnalysisContext
from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.models import AnalysisReport, Assignment, Submission
from school_lab.services.analysis import AnalysisService, AnalysisWork, AnalyzerFactory, AnalyzerRegistry
from school_lab.services.intake import ImportSummary, SubmissionService, import_source
from school_lab.services.jobs import AnalysisJobService, AnalysisRunner
from school_lab.services.ports import SubmissionSource
from school_lab.services.similarity import SimilarityReport, SimilarityService

BUILTIN_ANALYZERS: Mapping[str, AnalyzerFactory] = MappingProxyType({
    "length": LengthAnalyzer,
    "template": TemplateAnalyzer,
})


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Параметры анализа, входящие в config_hash отчётов."""

    mode: Literal["baseline", "stub"] = "baseline"
    config_version: str = "1"


@dataclass
class Application:
    config: AppConfig
    repository: InMemorySubmissionRepository
    registry: AnalyzerRegistry
    submission_service: SubmissionService
    analysis_service: AnalysisService
    api: SubmissionApi
    assignments: Mapping[str, Assignment]
    similarity_service: SimilarityService

    def import_from(self, source: SubmissionSource) -> ImportSummary:
        return import_source(source, self.submission_service)

    def _submission_and_assignment(self, submission_id: str) -> tuple[Submission, Assignment]:
        submission = self.repository.get(submission_id)
        if submission is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} не принята")
        assignment = self.assignments.get(submission.assignment_id)
        if assignment is None:
            raise AnalysisFailure(f"Неизвестное задание {submission.assignment_id!r}")
        return submission, assignment

    def context_for(self, submission_id: str) -> AnalysisContext:
        _, assignment = self._submission_and_assignment(submission_id)
        return AnalysisContext(
            assignment,
            mode=self.config.mode,
            config_version=self.config.config_version,
            submissions=self.repository,
        )

    def analyze(self, submission_id: str, analyzer_name: str) -> AnalysisReport:
        return self.analysis_service.run(submission_id, analyzer_name, self.context_for(submission_id))

    def create_job_service(
        self,
        *,
        concurrency_limit: int = 3,
        queue_limit: int = 20,
        timeout_seconds: float = 10.0,
        runner: AnalysisRunner = run_in_process,
    ) -> AnalysisJobService:
        def prepare(submission_id: str, analyzer_id: str) -> AnalysisWork:
            context = replace(self.context_for(submission_id), submissions=None)
            return self.analysis_service.prepare(submission_id, analyzer_id, context)

        return AnalysisJobService(
            prepare, runner, concurrency_limit=concurrency_limit, queue_limit=queue_limit,
            timeout_seconds=timeout_seconds,
        )

    def compare(
        self,
        submission_id: str,
        *,
        k: int,
        use_index: bool = False,
        review_threshold: float | None = None,
    ) -> SimilarityReport:
        submission, assignment = self._submission_and_assignment(submission_id)
        index = self.similarity_service.build_index(assignment, self.repository) if use_index else None
        return self.similarity_service.top_matches(
            submission, assignment, self.repository, k=k, index=index, review_threshold=review_threshold,
        )


def build_registry(extra_analyzers: Mapping[str, AnalyzerFactory] | None = None) -> AnalyzerRegistry:
    registry = AnalyzerRegistry()
    for name, factory in {**BUILTIN_ANALYZERS, **(extra_analyzers or {})}.items():
        registry.register(name, factory)
    return registry


def build_application(
    assignments: Mapping[str, Assignment] | None = None,
    *,
    config: AppConfig | None = None,
    extra_analyzers: Mapping[str, AnalyzerFactory] | None = None,
) -> Application:
    repository = InMemorySubmissionRepository()
    registry = build_registry(extra_analyzers)
    submission_service = SubmissionService(repository)
    return Application(
        config=config or AppConfig(),
        repository=repository,
        registry=registry,
        submission_service=submission_service,
        analysis_service=AnalysisService(repository, registry),
        api=SubmissionApi(submission_service),
        assignments=dict(assignments or {}),
        similarity_service=SimilarityService(),
    )
