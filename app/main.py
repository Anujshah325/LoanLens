from dotenv import load_dotenv
load_dotenv()

import sys
import asyncio
import platform

sys.stdout.reconfigure(encoding='utf-8')

if sys.platform == "win32":
    # Python 3.13's platform module can hang indefinitely querying WMI on some
    # Windows configurations. SQLAlchemy and Boto3 trigger this, freezing startup.
    # We monkeypatch platform.uname directly to bypass WMI completely.
    # Prevent MLFlow UnicodeEncodeError when printing emojis to Windows console
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding='utf-8')

    import collections
    uname_result = collections.namedtuple('uname_result', ['system', 'node', 'release', 'version', 'machine', 'processor'])
    platform.uname = lambda: uname_result('Windows', 'DESKTOP', '10', '10.0.19041', 'AMD64', 'AMD64')
    platform.system = lambda: 'Windows'
    platform.machine = lambda: 'AMD64'
    platform.win32_ver = lambda *args, **kwargs: ('10', '10.0.19041', 'SP0', 'Multiprocessor Free')
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
import logging
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import text
from app.api.errors import register_error_handlers
from app.api.routers.admin import router as admin_router
from app.api.routers.audit import router as audit_v2_router
from app.api.routers.auth import router as auth_router
from app.api.routes import router
from app.core.database import init_db, AsyncSessionLocal
from app.core.config import settings
from app.core.middleware import RequestIDMiddleware
from app.core.rate_limit import limiter
from app.core.storage import check_storage_ready
from app.services.reviewer_service import bootstrap_admin_if_needed
from app.engine.policy import PolicyValidationError
from app.services.policy_service import load_profiles_from_dir, sync_profiles
from app.api.routers.policies import router as policies_router
from app.api.routers.applications import router as applications_router
from app.api.routers.reviews import router as reviews_router
from app.api.routers.submissions import router as submissions_router
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.memory import MemorySaver
from app.services.workflow import initialize_graph

from app.core.logging import configure_logging
from app.core.cleanup import run_cleanup

configure_logging()
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    print("[startup] Cleaning stale uploads...", flush=True)
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, run_cleanup)

    # S3 bucket connectivity check runs in a thread to avoid blocking startup.
    from app.core.storage import ensure_bucket_exists
    print("[startup] Checking S3 bucket connectivity...", flush=True)
    try:
        await asyncio.wait_for(loop.run_in_executor(None, ensure_bucket_exists), timeout=10.0)
    except asyncio.TimeoutError:
        print("[startup WARNING] S3 bucket check timed out. Uploads may fail if credentials are wrong.", flush=True)
    except Exception as exc:
        print(f"[startup WARNING] S3 check: {exc}", flush=True)

    # Policy profiles are validated before anything else: an invalid profile must stop
    # startup in every environment (M11 §4, R-13), whether or not the DB is reachable.
    print("[startup] Validating policy profiles...", flush=True)
    policy_profiles = load_profiles_from_dir(settings.POLICY_PROFILES_DIR)
    print(f"[startup] {len(policy_profiles)} policy profile(s) valid.", flush=True)

    print("[startup] Connecting to PostgreSQL database...", flush=True)
    try:
        await asyncio.wait_for(init_db(), timeout=15.0)
        print("[startup] Database connectivity verified.", flush=True)
    except Exception as exc:
        print(f"[startup WARNING] DB init warning/timeout: {exc}. Server will start.", flush=True)
    else:
        try:
            async with AsyncSessionLocal() as db:
                await bootstrap_admin_if_needed(db, settings.BOOTSTRAP_ADMIN_API_KEY)
        except Exception:
            # Most common cause: migrations not applied (no `reviewers` table).
            logger.exception(
                "Admin bootstrap failed. Is the database migrated? "
                "Run `uv run alembic upgrade head`. Admin endpoints are unusable until fixed."
            )
        try:
            async with AsyncSessionLocal() as db:
                await sync_profiles(db, policy_profiles)
        except PolicyValidationError:
            # e.g. a profile file changed without a version bump: refuse to start (R-14).
            raise
        except Exception:
            logger.exception(
                "Policy profile sync failed. Is the database migrated? "
                "Run `uv run alembic upgrade head`. Applications cannot be created until fixed."
            )

    print("[startup] Initializing LangGraph checkpointer...", flush=True)
    try:
        from psycopg_pool import AsyncConnectionPool
        
        # Explicitly set max_idle=240 (4 mins) to prevent Neon DB from silently dropping
        # idle TCP connections (which happens at 5 mins), causing SSL SYSCALL errors.
        async with AsyncConnectionPool(
            conninfo=settings.langgraph_database_url,
            min_size=0,
            max_size=10,
            max_idle=30.0,
            max_lifetime=600.0,
            kwargs={"autocommit": True}
        ) as pool:
            checkpointer = AsyncPostgresSaver(pool)
            await asyncio.wait_for(checkpointer.setup(), timeout=15.0)
            print("[startup] LangGraph checkpointer ready.", flush=True)
            app.state.checkpointer = checkpointer
            app.state.checkpointer_type = "AsyncPostgresSaver"
            initialize_graph(checkpointer)
            yield
    except Exception as exc:
        if settings.APP_ENV not in {"dev", "test"}:
            logger.error(
                "PostgreSQL checkpointer unavailable in APP_ENV='%s'; refusing to start.",
                settings.APP_ENV,
            )
            raise
        print(f"[startup WARNING] PostgreSQL checkpointer unavailable ({exc}). Using MemorySaver fallback.", flush=True)
        checkpointer = MemorySaver()
        app.state.checkpointer = checkpointer
        app.state.checkpointer_type = "MemorySaver"
        initialize_graph(checkpointer)
        yield

    # Cleanup on shutdown
    print("[shutdown] Shutting down server...", flush=True)


app = FastAPI(
    title="LoanLens API",
    description="MSME underwriting copilot for lenders: verifies declared loan application figures against borrower documents with deterministic calculations and a tamper-evident audit ledger.",
    version=settings.APP_VERSION,
    lifespan=lifespan
)
app.state.checkpointer = None
app.state.checkpointer_type = "uninitialized"

# --- Middleware & exception handlers ---
app.add_middleware(RequestIDMiddleware)   # Must be outermost — assigns ID before everything else.
app.state.limiter = limiter
register_error_handlers(app)
app.add_middleware(SlowAPIMiddleware)
# CORS: origins are parsed from the comma-separated ALLOWED_ORIGINS env var.
# Empty string (default) means no cross-origin requests allowed — safe by default.
_origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["X-API-Key", "X-Request-ID", "Content-Type"],
    expose_headers=["X-Request-ID"],
)

app.include_router(router, prefix="/api/v1")
app.include_router(audit_v2_router, prefix="/api/v1")
app.include_router(admin_router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api/v1")
app.include_router(policies_router, prefix="/api/v1")
app.include_router(applications_router, prefix="/api/v1")
app.include_router(reviews_router, prefix="/api/v1")
app.include_router(submissions_router, prefix="/api/v1")


@app.get("/health")
async def health_check():
    """Liveness probe — confirms the API process is running without dependency checks."""
    return {"status": "ok", "version": settings.APP_VERSION}


@app.get("/ready")
async def readiness_check(request: Request):
    """Readiness probe — checks database, object storage, and checkpointer state."""
    db_status = "connected"
    storage_status = "connected"
    ready = True

    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        db_status = "unreachable"
        ready = False

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, check_storage_ready)
    except Exception:
        storage_status = "unreachable"
        ready = False

    checkpointer_type = getattr(request.app.state, "checkpointer_type", "uninitialized")
    payload = {
        "status": "ready" if ready else "not_ready",
        "database": db_status,
        "storage": storage_status,
        "checkpointer": checkpointer_type,
        "version": settings.APP_VERSION,
    }
    if not ready:
        return JSONResponse(status_code=503, content=payload)
    return payload
