from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
import logging
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import text
from app.api.routes import router
from app.core.database import init_db, AsyncSessionLocal
from app.core.config import settings
from app.core.middleware import RequestIDMiddleware
from app.core.rate_limit import limiter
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

    print("[startup] Connecting to PostgreSQL database...", flush=True)
    try:
        await asyncio.wait_for(init_db(), timeout=15.0)
        print("[startup] Database schema & triggers initialized successfully.", flush=True)
    except Exception as exc:
        print(f"[startup WARNING] DB init warning/timeout: {exc}. Server will start.", flush=True)

    print("[startup] Initializing LangGraph checkpointer...", flush=True)
    try:
        from psycopg_pool import AsyncConnectionPool
        
        # Explicitly set max_idle=240 (4 mins) to prevent Neon DB from silently dropping
        # idle TCP connections (which happens at 5 mins), causing SSL SYSCALL errors.
        async with AsyncConnectionPool(
            conninfo=settings.langgraph_database_url,
            max_idle=240.0,
            max_lifetime=1800.0,
            kwargs={"autocommit": True}
        ) as pool:
            checkpointer = AsyncPostgresSaver(pool)
            await asyncio.wait_for(checkpointer.setup(), timeout=15.0)
            print("[startup] LangGraph checkpointer ready.", flush=True)
            initialize_graph(checkpointer)
            yield
    except Exception as exc:
        print(f"[startup WARNING] PostgreSQL checkpointer unavailable ({exc}). Using MemorySaver fallback.", flush=True)
        checkpointer = MemorySaver()
        initialize_graph(checkpointer)
        yield

    # Cleanup on shutdown
    print("[shutdown] Shutting down server...", flush=True)


app = FastAPI(
    title="Governance-Aligned Financial Pipeline",
    description="Multi-agent financial document analysis with cryptographic audit trail.",
    version="1.1.0",
    lifespan=lifespan
)

# --- Middleware (registered outermost-first) ---
app.add_middleware(RequestIDMiddleware)   # Must be outermost — assigns ID before everything else.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)
# CORS: origins are parsed from the comma-separated ALLOWED_ORIGINS env var.
# Empty string (default) means no cross-origin requests allowed — safe by default.
_origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["X-API-Key", "X-Request-ID", "Content-Type"],
    expose_headers=["X-Request-ID"],
)

app.include_router(router, prefix="/api/v1")


@app.get("/health")
async def health_check():
    """Deep health check — verifies database connectivity."""
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "healthy", "database": "connected", "version": "1.1.0"}
    except Exception:
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "database": "unreachable", "version": "1.1.0"},
        )
