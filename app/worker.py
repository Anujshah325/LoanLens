"""
app/worker.py
-------------
Celery application for LoanLens background tasks (ingestion, workflow, webhooks) and the
per-process event loop / LangGraph checkpointer they share.
"""

import app.core.bootstrap  # noqa: F401  (must run first: .env, UTF-8 console, Windows fixes)

# isort: split
import asyncio
import logging
import sys
import threading

from celery import Celery
from celery.signals import worker_process_shutdown
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from app.core.config import settings

logger = logging.getLogger(__name__)

celery_app = Celery(
    "loanlens_worker",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    # v2 task modules (thin wrappers in app/tasks); imported by the worker at startup.
    include=["app.tasks.ingestion", "app.tasks.workflow", "app.tasks.webhooks"],
)

_worker_loop: asyncio.AbstractEventLoop | None = None
_worker_loop_thread: threading.Thread | None = None
_worker_loop_lock = threading.Lock()
_worker_pool = None
_worker_checkpointer = None


def _ensure_worker_loop() -> asyncio.AbstractEventLoop:
    """Return a persistent event loop running on a daemon thread for this worker process."""
    global _worker_loop, _worker_loop_thread
    with _worker_loop_lock:
        if _worker_loop is None or _worker_loop.is_closed():
            if sys.platform == "win32":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=_runner, name="celery-async-loop", daemon=True)
            thread.start()
            ready.wait()
            _worker_loop = loop
            _worker_loop_thread = thread
        return _worker_loop


def run_async(coro):
    """Run an async coroutine on the worker process's persistent event loop."""
    loop = _ensure_worker_loop()
    return asyncio.run_coroutine_threadsafe(coro, loop).result()


async def _get_worker_checkpointer():
    """Return the shared per-worker-process LangGraph checkpointer (BUG-14)."""
    global _worker_pool, _worker_checkpointer
    if _worker_checkpointer is not None:
        return _worker_checkpointer

    try:
        from psycopg_pool import AsyncConnectionPool

        pool = AsyncConnectionPool(
            conninfo=settings.langgraph_database_url,
            min_size=0,
            max_size=5,
            max_idle=30.0,
            max_lifetime=600.0,
            kwargs={"autocommit": True},
            open=False,
        )
        await pool.open()
        checkpointer = AsyncPostgresSaver(pool)
        await asyncio.wait_for(checkpointer.setup(), timeout=15.0)
        _worker_pool = pool
        _worker_checkpointer = checkpointer
        return _worker_checkpointer
    except Exception as exc:
        if settings.APP_ENV not in {"dev", "test"}:
            raise RuntimeError(
                f"PostgreSQL checkpointer unavailable in worker (APP_ENV={settings.APP_ENV})."
            ) from exc
        logger.warning(
            "Worker PostgreSQL checkpointer unavailable (%s); using MemorySaver in APP_ENV=%s.",
            exc,
            settings.APP_ENV,
        )
        _worker_checkpointer = MemorySaver()
        return _worker_checkpointer


@worker_process_shutdown.connect
def _shutdown_worker_resources(**kwargs) -> None:
    """Close the worker checkpointer pool and event loop on worker shutdown."""
    global _worker_pool, _worker_checkpointer, _worker_loop
    if _worker_pool is not None and _worker_loop is not None and not _worker_loop.is_closed():
        try:
            asyncio.run_coroutine_threadsafe(_worker_pool.close(), _worker_loop).result(timeout=5.0)
        except Exception:
            pass
    _worker_pool = None
    _worker_checkpointer = None
    if _worker_loop is not None and not _worker_loop.is_closed():
        _worker_loop.call_soon_threadsafe(_worker_loop.stop)
        _worker_loop = None
