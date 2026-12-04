import asyncio
import hashlib
import logging
import os
import platform
import sys
import threading
import uuid

from celery import Celery
from celery.signals import worker_process_shutdown
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

if sys.platform == "win32":
    # Python 3.13's platform module can hang indefinitely querying WMI on some
    # Windows configurations. SQLAlchemy and Boto3 trigger this, freezing startup.
    # We monkeypatch platform.uname directly to bypass WMI completely.
    import collections
    uname_result = collections.namedtuple('uname_result', ['system', 'node', 'release', 'version', 'machine', 'processor'])
    platform.uname = lambda: uname_result('Windows', 'DESKTOP', '10', '10.0.19041', 'AMD64', 'AMD64')
    platform.system = lambda: 'Windows'
    platform.machine = lambda: 'AMD64'
    platform.win32_ver = lambda *args, **kwargs: ('10', '10.0.19041', 'SP0', 'Multiprocessor Free')
    
    # Fix psycopg InterfaceError on Windows by using the Selector event loop
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    
    # Fix psycopg InterfaceError on Windows by using the Selector event loop
    import asyncio
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.core.config import settings
from app.core.database import AsyncSessionLocal, save_document_evidence, DocumentEvidence
from app.core.storage import download_file
from app.services.parser import parse_financial_evidence
from app.services.document_service import _make_json_safe, MAX_UPLOAD_SIZE, UPLOAD_DIR

logger = logging.getLogger(__name__)

celery_app = Celery(
    "governance_worker",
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

def compute_file_hash(file_path: str) -> str:
    """Computes the SHA-256 hash of a file."""
    sha256_hash = hashlib.sha256()
    with open(file_path, "rb") as f:
        for byte_block in iter(lambda: f.read(4096), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()

@celery_app.task(bind=True, name="process_document_task")
def process_document_task(self, document_id: str, borrower_id: str, document_type: str, s3_key: str | None = None):
    """
    Celery task that downloads the file from S3, validates it, and triggers parsing.
    """
    logger.info("Starting processing for document_id: %s", document_id)
    
    file_path = os.path.join(UPLOAD_DIR, f"{document_id}.pdf")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    
    try:
        # Step 1: Download from S3 (if s3_key provided)
        if s3_key:
            logger.info("Downloading s3://%s/%s to %s", settings.S3_BUCKET_NAME, s3_key, file_path)
            download_file(s3_key, file_path)
        else:
            logger.info("Skipping S3 download, assuming local file upload for %s", document_id)
        
        # Step 2: Validate file
        file_size = os.path.getsize(file_path)
        if file_size > MAX_UPLOAD_SIZE:
            raise ValueError(f"File exceeds {MAX_UPLOAD_SIZE // (1024 * 1024)}MB limit.")
        
        with open(file_path, "rb") as f:
            magic_bytes = f.read(5)
        if magic_bytes != b"%PDF-":
            raise ValueError("File is not a valid PDF.")
            
        # Compute Cryptographic Checksum for the Ledger
        file_checksum = compute_file_hash(file_path)
        logger.info("Computed SHA-256 checksum for %s: %s", document_id, file_checksum)
            
        # Step 3: Parse Document
        logger.info("Parsing document %s...", document_id)
        # Note: in Stage 2 this will change to the layout-aware parser
        extracted_evidence = parse_financial_evidence(file_path)
        extracted_evidence["file_checksum"] = file_checksum
        
        # Step 4: Save to Database
        logger.info("Saving evidence for document %s...", document_id)
        async def save_to_db():
            async with AsyncSessionLocal() as session:
                # We need to update the existing document record or insert a new one
                doc = await save_document_evidence(
                    session=session,
                    borrower_id=borrower_id,
                    document_type=document_type,
                    file_path=file_path,
                    structured_data=_make_json_safe(extracted_evidence),
                    status="COMPLETED",
                    doc_id=uuid.UUID(document_id),
                    file_checksum=file_checksum,
                )
                return doc.id
                
        run_async(save_to_db())
        logger.info("Successfully processed document %s", document_id)
        
        return {"status": "success", "document_id": document_id}
        
    except ValueError as e:
        logger.error("Validation error for document %s: %s", document_id, e)
        # Mark as failed in DB
        async def mark_failed():
            async with AsyncSessionLocal() as session:
                from sqlalchemy import update
                await session.execute(
                    update(DocumentEvidence)
                    .where(DocumentEvidence.id == uuid.UUID(document_id))
                    .values(status=f"FAILED: {str(e)}")
                )
                await session.commit()
        run_async(mark_failed())
        return {"status": "error", "error_type": "validation_error", "message": str(e)}
    except Exception as e:
        logger.exception("Processing error for document %s: %s", document_id, e)
        async def mark_failed():
            async with AsyncSessionLocal() as session:
                from sqlalchemy import update
                await session.execute(
                    update(DocumentEvidence)
                    .where(DocumentEvidence.id == uuid.UUID(document_id))
                    .values(status="FAILED")
                )
                await session.commit()
        run_async(mark_failed())
        return {"status": "error", "error_type": "processing_error", "message": str(e)}
    finally:
        pass


@celery_app.task(bind=True, name="loanlens.workflow.run_legacy")
def run_workflow_task(
    self,
    thread_id: str,
    borrower_id: str,
    callback_url: str | None = None,
) -> dict:
    """Execute the LangGraph workflow in the background with a shared worker checkpointer."""
    logger.info("Running background workflow thread_id=%s borrower_id=%s", thread_id, borrower_id)

    async def _run() -> dict:
        from app.services.workflow_service import workflow_orchestration_service

        checkpointer = await _get_worker_checkpointer()
        return await workflow_orchestration_service.start(
            borrower_id=borrower_id,
            callback_url=callback_url,
            checkpointer=checkpointer,
            thread_id=thread_id,
        )

    return run_async(_run())
