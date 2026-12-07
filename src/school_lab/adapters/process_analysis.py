"""Выполняет один синхронный анализ в отдельном процессе."""

import asyncio
from multiprocessing import get_context
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess

from school_lab.domain.errors import AnalysisFailure
from school_lab.domain.models import AnalysisReport
from school_lab.services.analysis import AnalysisWork


def _worker(output: Connection, work: AnalysisWork) -> None:
    with output:
        try:
            report = work.run()
        except Exception as exc:
            output.send(f"{type(exc).__name__}: {exc}")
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


async def run_in_process(work: AnalysisWork) -> AnalysisReport:
    context = get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=_worker, args=(writer, work), daemon=True)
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
        raise AnalysisFailure("Процесс анализа завершился без результата") from exc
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
    raise AnalysisFailure(str(result))
