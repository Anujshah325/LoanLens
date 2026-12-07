"""
app/core/cleanup.py
-------------------
Upload file retention management.

Scans the uploads directory and deletes any file older than UPLOAD_RETENTION_DAYS.
This is called once at application startup via the lifespan hook, so stale files
are cleaned automatically on every server restart. For continuous cleanup in a
long-running server, call run_cleanup() periodically (e.g., via APScheduler or
a cron job in the container).

Design decisions:
  - Files are deleted by mtime (last-modified time), not creation time,
    because mtime is more reliable across filesystems.
  - Errors deleting individual files are logged but don't raise — one
    undeletable file (e.g., locked by another process) shouldn't abort startup.
  - The UPLOAD_DIR is resolved from the same constant used in routes.py to
    ensure both always point at the same directory.
"""
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

UPLOAD_DIR = "uploads"
UPLOAD_RETENTION_DAYS: int = int(os.getenv("UPLOAD_RETENTION_DAYS", "90"))


def run_cleanup(upload_dir: str = UPLOAD_DIR, retention_days: int = UPLOAD_RETENTION_DAYS) -> int:
    """
    Deletes uploaded PDF files older than `retention_days`.

    Args:
        upload_dir: Directory to scan (default: "uploads").
        retention_days: Files older than this many days will be deleted.

    Returns:
        Number of files deleted.
    """
    cutoff = time.time() - (retention_days * 86400)
    deleted = 0
    upload_path = Path(upload_dir)

    if not upload_path.exists():
        logger.debug("Upload dir '%s' does not exist — skipping cleanup.", upload_dir)
        return 0

    for file in upload_path.iterdir():
        if not file.is_file():
            continue
        try:
            if file.stat().st_mtime < cutoff:
                file.unlink()
                deleted += 1
                logger.info(
                    "[ cleanup ] Deleted stale upload: %s (age > %d days)",
                    file.name,
                    retention_days,
                )
        except Exception as exc:
            logger.warning("[ cleanup ] Could not delete %s: %s", file.name, exc)

    if deleted:
        logger.info("[ cleanup ] Removed %d stale upload(s).", deleted)
    else:
        logger.info("[ cleanup ] No stale uploads found (retention=%d days).", retention_days)

    return deleted
