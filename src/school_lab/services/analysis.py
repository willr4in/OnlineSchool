"""Сервис анализа и реестр фабрик анализаторов."""

from collections.abc import Callable
from dataclasses import dataclass

from school_lab.domain.analysis import AnalysisContext, Analyzer, validate_report
from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.models import AnalysisReport, Submission
from school_lab.services.ports import SubmissionRepository

AnalyzerFactory = Callable[[], Analyzer]


class AnalyzerRegistry:
    """Явный реестр фабрик. Создаётся при сборке приложения и передаётся сервису."""

    def __init__(self) -> None:
        self._factories: dict[str, AnalyzerFactory] = {}

    def register(self, name: str, factory: AnalyzerFactory) -> None:
        if not name.strip():
            raise AnalysisFailure("Имя анализатора не может быть пустым")
        if name in self._factories:
            raise AnalysisFailure(f"Анализатор {name!r} уже зарегистрирован")
        self._factories[name] = factory

    def factory(self, name: str) -> AnalyzerFactory:
        try:
            return self._factories[name]
        except KeyError as exc:
            raise AnalysisFailure(f"Неизвестный анализатор: {name}") from exc

    def create(self, name: str) -> Analyzer:
        return _create_analyzer(name, self.factory(name))

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories)


def _create_analyzer(name: str, factory: AnalyzerFactory) -> Analyzer:
    analyzer = factory()
    if analyzer.analyzer_id != name:
        raise AnalysisFailure(f"Имя регистрации {name!r} не совпадает с analyzer_id")
    return analyzer


@dataclass(frozen=True, slots=True)
class AnalysisWork:
    submission: Submission
    context: AnalysisContext
    analyzer_id: str
    factory: AnalyzerFactory

    def run(self) -> AnalysisReport:
        analyzer = _create_analyzer(self.analyzer_id, self.factory)
        try:
            report = analyzer.analyze(self.submission, self.context)
        except AnalysisFailure:
            raise
        except Exception as exc:
            raise AnalysisFailure(
                f"Анализатор {self.analyzer_id!r} завершился ошибкой: {type(exc).__name__}: {exc}"
            ) from exc
        validate_report(report, self.submission, self.context)
        if report.analyzer_id != analyzer.analyzer_id or report.analyzer_version != analyzer.analyzer_version:
            raise AnalysisFailure("Отчёт не соответствует вызванному анализатору")
        return report


class AnalysisService:
    def __init__(self, repository: SubmissionRepository, registry: AnalyzerRegistry) -> None:
        self.repository = repository
        self.registry = registry

    def prepare(self, submission_id: str, analyzer_name: str, context: AnalysisContext) -> AnalysisWork:
        submission = self.repository.get(submission_id)
        if submission is None:
            raise AnalysisFailure(f"Сдача {submission_id!r} не принята; анализ невозможен")
        if submission.assignment_id != context.assignment.assignment_id:
            raise AnalysisFailure("Контекст относится к другому заданию")
        return AnalysisWork(submission, context, analyzer_name, self.registry.factory(analyzer_name))

    def run(self, submission_id: str, analyzer_name: str, context: AnalysisContext) -> AnalysisReport:
        return self.prepare(submission_id, analyzer_name, context).run()
