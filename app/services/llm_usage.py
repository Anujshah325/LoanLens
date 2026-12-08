"""
app/services/llm_usage.py
-------------------------
Per-call LLM usage telemetry: purpose, provider, model, tokens, latency, success
(M15 §2.2, EVALUATION_PLAN EV-02, D-068).

How it fits together:
- `build_llm()` attaches one `UsageCallbackHandler` to every chat model it creates, so all
  calls are seen without touching business logic.
- Each call site passes `config=llm_call_config("<purpose>")`. Model clients are shared across
  purposes (cached by provider/model), so the purpose has to travel with the call.
- Every call is logged (counts and timings only, never prompt or document text, CODING_STANDARDS
  §6). When a `record_llm_usage()` block is active (the evaluation harness wraps each case in
  one), calls are also collected so cost and latency can be reported per application.
"""

import logging
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_core.runnables import RunnableConfig

logger = logging.getLogger(__name__)

PURPOSE_METADATA_KEY = "llm_purpose"
UNKNOWN_PURPOSE = "unknown"


@dataclass(frozen=True, slots=True)
class LLMCallRecord:
    purpose: str
    provider: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    ok: bool


class UsageRecorder:
    """Thread-safe collector for the calls made inside one `record_llm_usage()` block."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[LLMCallRecord] = []

    def add(self, record: LLMCallRecord) -> None:
        with self._lock:
            self._records.append(record)

    @property
    def records(self) -> list[LLMCallRecord]:
        with self._lock:
            return list(self._records)


_ACTIVE_RECORDER: ContextVar[UsageRecorder | None] = ContextVar("llm_usage_recorder", default=None)


@contextmanager
def record_llm_usage() -> Iterator[UsageRecorder]:
    """Collect every LLM call made in this context (and threads/tasks started from it)."""
    recorder = UsageRecorder()
    token = _ACTIVE_RECORDER.set(recorder)
    try:
        yield recorder
    finally:
        _ACTIVE_RECORDER.reset(token)


def begin_llm_recording() -> tuple[UsageRecorder, Token[UsageRecorder | None]]:
    """Start collecting calls; pair with `end_llm_recording(token)` (for long loop bodies)."""
    recorder = UsageRecorder()
    return recorder, _ACTIVE_RECORDER.set(recorder)


def end_llm_recording(token: Token[UsageRecorder | None]) -> None:
    _ACTIVE_RECORDER.reset(token)


def llm_call_config(purpose: str) -> RunnableConfig:
    """Per-call config that tells the usage handler what the call was for."""
    return {"metadata": {PURPOSE_METADATA_KEY: purpose}, "tags": [f"llm_purpose:{purpose}"]}


def _usage_from_result(response: LLMResult) -> tuple[int | None, int | None]:
    for generations in response.generations:
        for gen in generations:
            usage = getattr(getattr(gen, "message", None), "usage_metadata", None)
            if usage:
                return int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
    llm_output = response.llm_output or {}
    token_usage = llm_output.get("token_usage") or llm_output.get("usage") or {}
    if token_usage:
        in_tok = token_usage.get("prompt_tokens", token_usage.get("input_tokens"))
        out_tok = token_usage.get("completion_tokens", token_usage.get("output_tokens"))
        return (
            int(in_tok) if in_tok is not None else None,
            int(out_tok) if out_tok is not None else None,
        )
    return None, None


def _usage_from_error(error: BaseException) -> tuple[int | None, int | None]:
    """Some failures are billed: the OpenAI client raises e.g. LengthFinishReasonError after the
    provider generated (and charged) a full response; it carries that response's usage."""
    usage = getattr(getattr(error, "completion", None), "usage", None)
    if usage is None:
        return None, None
    in_tok = getattr(usage, "prompt_tokens", None)
    out_tok = getattr(usage, "completion_tokens", None)
    return (
        int(in_tok) if in_tok is not None else None,
        int(out_tok) if out_tok is not None else None,
    )


class UsageCallbackHandler(BaseCallbackHandler):
    """Times each model call and reads token usage from the provider response."""

    run_inline = True  # run in the calling thread so the active recorder context is visible

    def __init__(self, provider: str, model: str) -> None:
        self.provider = provider
        self.model = model
        self._lock = threading.Lock()
        self._started: dict[uuid.UUID, tuple[float, str]] = {}

    def _start(self, run_id: uuid.UUID, metadata: dict[str, Any] | None) -> None:
        purpose = str((metadata or {}).get(PURPOSE_METADATA_KEY) or UNKNOWN_PURPOSE)
        with self._lock:
            self._started[run_id] = (time.perf_counter(), purpose)

    def _finish(
        self,
        run_id: uuid.UUID,
        *,
        ok: bool,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        with self._lock:
            started, purpose = self._started.pop(run_id, (time.perf_counter(), UNKNOWN_PURPOSE))
        record = LLMCallRecord(
            purpose=purpose,
            provider=self.provider,
            model=self.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=int((time.perf_counter() - started) * 1000),
            ok=ok,
        )
        logger.info(
            "LLM call purpose=%s provider=%s model=%s input_tokens=%s output_tokens=%s "
            "latency_ms=%d ok=%s",
            record.purpose,
            record.provider,
            record.model,
            record.input_tokens,
            record.output_tokens,
            record.latency_ms,
            record.ok,
        )
        recorder = _ACTIVE_RECORDER.get()
        if recorder is not None:
            recorder.add(record)

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: uuid.UUID,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(run_id, metadata)

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: uuid.UUID,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(run_id, metadata)

    def on_llm_end(self, response: LLMResult, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        in_tok, out_tok = _usage_from_result(response)
        self._finish(run_id, ok=True, input_tokens=in_tok, output_tokens=out_tok)

    def on_llm_error(self, error: BaseException, *, run_id: uuid.UUID, **kwargs: Any) -> None:
        in_tok, out_tok = _usage_from_error(error)
        self._finish(run_id, ok=False, input_tokens=in_tok, output_tokens=out_tok)
