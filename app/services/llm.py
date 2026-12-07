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
from langchain_openai import ChatOpenAI
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

from app.core.config import settings
from app.services.llm_usage import UsageCallbackHandler

logger = logging.getLogger(__name__)

NVIDIA_NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
LLMPurpose = Literal["splitter", "column_mapper", "classifier", "vision", "review", "memo"]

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


def _build_provider_model(provider: str, model_id: str) -> BaseChatModel | None:
    if provider == "openai" and settings.OPENAI_API_KEY:
        logger.info("Using LLM provider: openai (%s)", model_id)
        return ChatOpenAI(
            model=model_id,
            api_key=settings.OPENAI_API_KEY,
            temperature=0,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            callbacks=[UsageCallbackHandler(provider, model_id)],
        )
    if provider == "anthropic" and settings.ANTHROPIC_API_KEY:
        logger.info("Using LLM provider: anthropic (%s)", model_id)
        return ChatAnthropic(
            model=model_id,
            api_key=settings.ANTHROPIC_API_KEY,
            temperature=0,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            callbacks=[UsageCallbackHandler(provider, model_id)],
        )
    if provider == "nvidia" and settings.NVIDIA_API_KEY:
        logger.info("Using LLM provider: nvidia (%s)", model_id)
        return ChatOpenAI(
            model=model_id,
            api_key=settings.NVIDIA_API_KEY,
            base_url=NVIDIA_NIM_BASE_URL,
            temperature=0,
            max_tokens=4096,
            timeout=settings.LLM_TIMEOUT_SECONDS,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            callbacks=[UsageCallbackHandler(provider, model_id)],
        )
    return None


def build_llm(model_override: str | None = None) -> BaseChatModel | None:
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

    default_model_attr = {
        "openai": settings.OPENAI_MODEL,
        "anthropic": settings.ANTHROPIC_MODEL,
        "nvidia": settings.NVIDIA_MODEL,
    }
    if provider not in default_model_attr:
        raise ValueError(f"Unsupported LLM_PROVIDER: '{settings.LLM_PROVIDER}'")

    model_id = model_override or default_model_attr[provider]
    client = _build_provider_model(provider, model_id)
    if client is not None:
        return client

    key_attr = {
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "nvidia": "NVIDIA_API_KEY",
    }
    if not is_dev_or_test:
        raise ValueError(
            f"Missing API key for LLM_PROVIDER='{provider}' in APP_ENV='{settings.APP_ENV}'."
        )

    logger.warning(
        "No API key configured for LLM_PROVIDER='%s' (%s) in APP_ENV='%s'. Running in mock mode.",
        provider,
        key_attr[provider],
        settings.APP_ENV,
    )
    return None


def get_llm(purpose: LLMPurpose = "review") -> BaseChatModel | None:
    """Lazy, cached accessor for the configured chat or vision model."""
    provider, model_id = llm_identity()
    target_model = settings.vision_model_id() if purpose == "vision" else model_id
    if target_model is None:
        return None
    cache_key = (provider, target_model)
    if cache_key not in _llm_cache:
        _llm_cache[cache_key] = build_llm(model_override=target_model)
    return _llm_cache[cache_key]


def get_vision_llm() -> BaseChatModel | None:
    """Return configured multimodal vision model client, or None if vision/API disabled."""
    if not settings.ENABLE_VISION:
        return None
    return get_llm("vision")
