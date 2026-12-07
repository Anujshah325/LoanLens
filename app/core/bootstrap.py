"""
app/core/bootstrap.py
---------------------
Process start-up fixes that must run before any other import (SQLAlchemy, boto3, psycopg).
Imported first by `app/main.py` (API) and `app/worker.py` (Celery). Idempotent.

- `.env` is loaded into `os.environ` for libraries that read it directly (LangSmith, MLflow).
- The console is switched to UTF-8 (MLflow prints emoji; the Windows console would raise).
- Windows: Python 3.13's `platform` module can hang querying WMI, which SQLAlchemy and boto3
  trigger at import time, so `platform.uname` & co. are replaced with fixed values; and async
  psycopg needs the Selector event loop (D-060).
"""

import asyncio
import collections
import platform
import sys

from dotenv import load_dotenv

load_dotenv()

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

if sys.platform == "win32":
    _uname = collections.namedtuple(
        "uname_result", ["system", "node", "release", "version", "machine", "processor"]
    )
    platform.uname = lambda: _uname("Windows", "DESKTOP", "10", "10.0.19041", "AMD64", "AMD64")
    platform.system = lambda: "Windows"
    platform.machine = lambda: "AMD64"
    platform.win32_ver = lambda *args, **kwargs: ("10", "10.0.19041", "SP0", "Multiprocessor Free")
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
