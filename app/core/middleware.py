"""
app/core/middleware.py
----------------------
Request ID correlation middleware.

Generates a unique UUID per HTTP request and:
  1. Injects it into a context variable so it can be read in logs & MLflow tags.
  2. Echoes it back in the response header (X-Request-ID) so callers can
     correlate their logs with server logs.

If the caller already sends an X-Request-ID header (e.g., from a frontend or
API gateway), that value is preserved — this supports end-to-end tracing
across multiple services.
"""
import uuid
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware

# Module-level ContextVar — readable from any coroutine in the same request context.
# Use get_request_id() to retrieve it in loggers, MLflow tags, etc.
_request_id_var: ContextVar[str] = ContextVar("request_id", default="no-request-id")


def get_request_id() -> str:
    """Returns the current request's ID. Call from anywhere in the request lifecycle."""
    return _request_id_var.get()


class RequestIDMiddleware(BaseHTTPMiddleware):
    """
    Assigns a unique X-Request-ID to every incoming HTTP request.

    Priority:
      1. Re-uses an existing X-Request-ID header from the client (enables upstream tracing).
      2. Falls back to generating a fresh UUID4 if none is provided.
    """
    async def dispatch(self, request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        token = _request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            _request_id_var.reset(token)
        response.headers["X-Request-ID"] = request_id
        return response
