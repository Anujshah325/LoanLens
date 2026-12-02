"""Unit tests for LLM provider configuration and factory (M01, M12, P0-04)."""

import sys
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from app.core.config import Settings  # noqa: E402
from app.services.llm import build_llm, get_llm, llm_identity, reset_llm_cache  # noqa: E402

_BASE_KWARGS = {
    "_env_file": None,
    "POSTGRES_USER": "test",
    "POSTGRES_PASSWORD": "test-password",
    "POSTGRES_DB": "loanlens_test",
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5432",
    "AWS_ACCESS_KEY_ID": "test-key",
    "AWS_SECRET_ACCESS_KEY": "test-secret",
    "AWS_REGION": "us-east-1",
    "S3_BUCKET_NAME": "loanlens-test",
}


def test_gemini_provider_rejected():
    with pytest.raises(ValidationError, match="Invalid LLM_PROVIDER 'gemini'"):
        Settings(**_BASE_KWARGS, APP_ENV="dev", LLM_PROVIDER="gemini")


def test_invalid_app_env_rejected():
    with pytest.raises(ValidationError, match="Invalid APP_ENV"):
        Settings(**_BASE_KWARGS, APP_ENV="sandbox", LLM_PROVIDER="mock")


def test_mock_provider_allowed_in_dev_and_test_only():
    s_dev = Settings(**_BASE_KWARGS, APP_ENV="dev", LLM_PROVIDER="mock")
    s_test = Settings(**_BASE_KWARGS, APP_ENV="test", LLM_PROVIDER="mock")
    assert s_dev.llm_identity() == ("mock", None)
    assert s_test.llm_identity() == ("mock", None)

    for env in ("staging", "prod"):
        with pytest.raises(ValidationError, match="mock"):
            Settings(**_BASE_KWARGS, APP_ENV=env, LLM_PROVIDER="mock")


@pytest.mark.parametrize(
    ("provider", "key_field"),
    [
        ("openai", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("nvidia", "NVIDIA_API_KEY"),
    ],
)
def test_missing_provider_key_fails_outside_dev_and_test(
    provider: str, key_field: str, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(key_field, raising=False)
    with pytest.raises(ValidationError, match=key_field):
        Settings(**_BASE_KWARGS, APP_ENV="prod", LLM_PROVIDER=provider, **{key_field: None})

    with pytest.raises(ValidationError, match=key_field):
        Settings(**_BASE_KWARGS, APP_ENV="staging", LLM_PROVIDER=provider, **{key_field: None})

    # Allowed in dev/test (falls back to mock)
    s_dev = Settings(**_BASE_KWARGS, APP_ENV="dev", LLM_PROVIDER=provider, **{key_field: None})
    assert s_dev.llm_identity() == ("mock", None)


def test_anthropic_model_default_is_current(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    s = Settings(**_BASE_KWARGS, APP_ENV="dev", LLM_PROVIDER="mock")
    assert s.ANTHROPIC_MODEL == "claude-sonnet-5-5"


def test_llm_identity_returns_provider_and_model_when_key_present(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    s = Settings(
        **_BASE_KWARGS,
        APP_ENV="prod",
        LLM_PROVIDER="anthropic",
        ANTHROPIC_API_KEY="sk-ant-test-not-secret",
    )
    assert s.llm_identity() == ("anthropic", "claude-sonnet-5-5")


def test_build_llm_and_get_llm_mock_and_openai():
    reset_llm_cache()
    s_mock = Settings(**_BASE_KWARGS, APP_ENV="test", LLM_PROVIDER="mock")
    with patch("app.services.llm.settings", s_mock):
        assert build_llm() is None
        assert get_llm("classifier") is None
        assert llm_identity() == ("mock", None)

    reset_llm_cache()
    s_openai = Settings(
        **_BASE_KWARGS,
        APP_ENV="prod",
        LLM_PROVIDER="openai",
        OPENAI_API_KEY="sk-test-not-secret",
    )
    mock_client = MagicMock()
    with (
        patch("app.services.llm.settings", s_openai),
        patch("app.services.llm.ChatOpenAI", return_value=mock_client) as mock_cls,
    ):
        client1 = get_llm("review")
        client2 = get_llm("memo")

    assert client1 is mock_client
    assert client2 is mock_client
    mock_cls.assert_called_once()
    assert mock_cls.call_args.kwargs["temperature"] == 0
    assert mock_cls.call_args.kwargs["model"] == "gpt-4o"


def test_langgraph_url_defaults_to_ssl_require_but_honours_postgres_ssl(monkeypatch):
    from app.core.config import Settings

    base = {
        "POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d",
        "POSTGRES_HOST": "h", "POSTGRES_PORT": "5432", "AWS_ACCESS_KEY_ID": "x",
        "AWS_SECRET_ACCESS_KEY": "x", "AWS_REGION": "x", "S3_BUCKET_NAME": "x",
        "APP_ENV": "test", "LLM_PROVIDER": "mock",
    }
    monkeypatch.delenv("POSTGRES_SSL", raising=False)
    assert "sslmode=require" in Settings(_env_file=None, **base).langgraph_database_url
    assert "sslmode=disable" in Settings(
        _env_file=None, POSTGRES_SSL="disable", **base
    ).langgraph_database_url
