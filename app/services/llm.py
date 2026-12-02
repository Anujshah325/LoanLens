"""
app/services/llm.py
-------------------
Centralized lazy LLM factory and identity helper (M12, P0-04).
Supports openai, anthropic, nvidia, and dev/test-only mock mode (D-020, D-027).
"""

import logging
from typing import Literal

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_nvidia_ai_endpoints import ChatNVIDIA
from langchain_openai import ChatOpenAI
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

from app.core.config import settings

logger = logging.getLogger(__name__)

LLMPurpose = Literal["splitter", "column_mapper", "classifier", "review", "memo"]

_llm_cache: dict[tuple[str, str], BaseChatModel | None] = {}

llm_retry = retry(
    stop=stop_after_attempt(settings.LLM_MAX_RETRIES),
    wait=wait_exponential(multiplier=1, min=2, max=8),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)


def llm_identity() -> tuple[str, str | None]:
    """Return (provider, model_id) for audit metadata and observability."""
    return settings.llm_identity()


def reset_llm_cache() -> None:
    """Clear the cached LLM client instances (primarily for tests)."""
    _llm_cache.clear()


def build_llm() -> BaseChatModel | None:
    """
    Construct a LangChain chat model from settings.
    Returns None in mock mode (allowed only when APP_ENV is 'dev' or 'test').
    """
    provider = settings.LLM_PROVIDER.lower()
    is_dev_or_test = settings.APP_ENV in {"dev", "test"}

    if provider == "mock":
        if not is_dev_or_test:
            raise ValueError("Mock LLM is not allowed outside dev/test.")
        logger.info("LLM provider set to 'mock' (APP_ENV=%s).", settings.APP_ENV)
        return None

    if provider == "openai":
        if settings.OPENAI_API_KEY:
            logger.info("Using LLM provider: openai (%s)", settings.OPENAI_MODEL)
            return ChatOpenAI(
                model=settings.OPENAI_MODEL,
                api_key=settings.OPENAI_API_KEY,
                temperature=0,
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
    elif provider == "anthropic":
        if settings.ANTHROPIC_API_KEY:
            logger.info("Using LLM provider: anthropic (%s)", settings.ANTHROPIC_MODEL)
            return ChatAnthropic(
                model=settings.ANTHROPIC_MODEL,
                api_key=settings.ANTHROPIC_API_KEY,
                temperature=0,
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
    elif provider == "nvidia":
        if settings.NVIDIA_API_KEY:
            logger.info("Using LLM provider: nvidia (%s)", settings.NVIDIA_MODEL)
            return ChatNVIDIA(
                model=settings.NVIDIA_MODEL,
                api_key=settings.NVIDIA_API_KEY,
                temperature=0,
                top_p=1,
                max_tokens=4096,
                timeout=settings.LLM_TIMEOUT_SECONDS,
            )
    else:
        raise ValueError(f"Unsupported LLM_PROVIDER: '{settings.LLM_PROVIDER}'")

    if not is_dev_or_test:
        raise ValueError(
            f"Missing API key for LLM_PROVIDER='{provider}' in APP_ENV='{settings.APP_ENV}'."
        )

    logger.warning(
        "No API key configured for LLM_PROVIDER='%s' in APP_ENV='%s'. Running in mock mode.",
        provider,
        settings.APP_ENV,
    )
    return None


def get_llm(purpose: LLMPurpose = "review") -> BaseChatModel | None:
    """Lazy, cached accessor for the configured chat model."""
    provider, model_id = llm_identity()
    cache_key = (provider, model_id or "mock")
    if cache_key not in _llm_cache:
        _llm_cache[cache_key] = build_llm()
    return _llm_cache[cache_key]
