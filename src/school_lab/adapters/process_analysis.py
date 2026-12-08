"""Выполняет один синхронный анализ в отдельном процессе."""

import asyncio
from multiprocessing import get_context, parent_process
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from os import _exit
from threading import Thread
from warnings import catch_warnings, simplefilter

from school_lab.domain.errors import AnalysisFailure, InvalidAnalysisCode, TransientAnalysisError
from school_lab.domain.models import AnalysisReport
from school_lab.services.analysis import AnalysisWork


def _exit_with_parent() -> None:
    parent = parent_process()
    if parent is not None:
        wait([parent.sentinel])
        _exit(1)


def _worker(output: Connection, work: AnalysisWork, check_syntax: bool) -> None:
    Thread(target=_exit_with_parent, daemon=True).start()
    with output:
        if check_syntax:
            try:
                with catch_warnings():
                    simplefilter("ignore", SyntaxWarning)
                    compile(work.submission.code, "<submission>", "exec", dont_inherit=True)
            except (SyntaxError, UnicodeError):
                output.send(("invalid_code", "Некорректный синтаксис Python"))
                return
        try:
            report = work.run()
        except TransientAnalysisError:
            output.send(("analyzer_unavailable", "Анализатор временно недоступен"))
        except Exception as exc:
            output.send(("analysis_failed", type(exc).__name__))
        else:
            output.send(report)


def _join(process: BaseProcess) -> None:
    process.join(0.25)
    if process.is_alive():
        process.kill()
        process.join()


async def _close_process(process: BaseProcess, reader: Connection, received: asyncio.Task[object]) -> None:
    try:
        await asyncio.to_thread(_join, process)
        await asyncio.gather(received, return_exceptions=True)
    finally:
        reader.close()
        process.close()


async def run_in_process(work: AnalysisWork, *, check_syntax: bool = False) -> AnalysisReport:
    context = get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=_worker, args=(writer, work, check_syntax), daemon=True)
    try:
        process.start()
    except BaseException:
        reader.close()
        process.close()
        raise
    finally:
        writer.close()

    received: asyncio.Task[object] = asyncio.create_task(asyncio.to_thread(reader.recv))
    try:
        result = await asyncio.shield(received)
    except (EOFError, OSError) as exc:
        raise TransientAnalysisError("Процесс анализа завершился без результата") from exc
    finally:
        if not received.done() and process.is_alive():
            process.kill()
        cleanup = asyncio.create_task(_close_process(process, reader, received))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    if isinstance(result, AnalysisReport):
        return result
    if isinstance(result, tuple) and len(result) == 2:
        code, message = result
        if code == "invalid_code":
            raise InvalidAnalysisCode(message)
        if code == "analyzer_unavailable":
            raise TransientAnalysisError(message)
        raise AnalysisFailure(message)
    raise AnalysisFailure("Неверный ответ процесса анализа")
