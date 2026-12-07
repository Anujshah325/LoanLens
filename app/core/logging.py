"""
app/core/logging.py
-------------------
Structured JSON logging configuration for production use.

In development (LOG_FORMAT=text), logs are emitted as human-readable text.
In production (LOG_FORMAT=json, the default), logs are emitted as single-line
JSON objects, making them trivially parseable by CloudWatch, Datadog, Loki, etc.

Each JSON log line automatically includes:
  - timestamp  : ISO-8601 UTC
  - level      : DEBUG / INFO / WARNING / ERROR / CRITICAL
  - name       : logger name (module path)
  - message    : the log message
  - request_id : the X-Request-ID for the current request (if set)

Usage:
    from app.core.logging import configure_logging
    configure_logging()           # call once at app startup

    import logging
    logger = logging.getLogger(__name__)
    logger.info("Workflow started", extra={"borrower_id": borrower_id})
"""
import logging
import os

from pythonjsonlogger.json import JsonFormatter

from app.core.middleware import get_request_id


class _RequestIDFilter(logging.Filter):
    """Injects the current request ID into every log record."""
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id()
        return True


def configure_logging(level: str = "INFO") -> None:
    """
    Configures the root logger with structured JSON output.
    Call once at application startup before any loggers are used.

    Args:
        level: Logging level string (default INFO). Can be overridden via
               the LOG_LEVEL environment variable.
    """
    log_level = os.getenv("LOG_LEVEL", level).upper()
    log_format = os.getenv("LOG_FORMAT", "json").lower()

    handler = logging.StreamHandler()
    handler.addFilter(_RequestIDFilter())

    if log_format == "json":
        fmt = JsonFormatter(
            fmt="%(asctime)s %(levelname)s %(name)s %(message)s %(request_id)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
            rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
        )
    else:
        # Human-readable format for local development
        fmt = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s [%(request_id)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    handler.setFormatter(fmt)

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)
    # Remove existing handlers (e.g., from basicConfig) to avoid duplicate output.
    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    # Quieten noisy third-party libraries.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
