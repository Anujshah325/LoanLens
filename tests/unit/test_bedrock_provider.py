"""Amazon Bedrock provider (D-073): config, model selection and credential isolation."""

import pytest
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.services import llm as llm_module

_BASE = {
    "_env_file": None,
    "POSTGRES_USER": "t",
    "POSTGRES_PASSWORD": "t",
    "POSTGRES_DB": "loanlens_test",
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5432",
    "AWS_ACCESS_KEY_ID": "minioadmin",
    "AWS_SECRET_ACCESS_KEY": "minioadmin123",
    "AWS_REGION": "us-east-1",
    "S3_BUCKET_NAME": "b",
}
FAKE_KEY = "bedrock-api-key-for-tests"


@pytest.fixture(autouse=True)
def _no_real_key(monkeypatch):
    """A developer's real key in .env is loaded into os.environ; tests must not see it."""
    for var in ("AWS_BEARER_TOKEN_BEDROCK", "BEDROCK_REGION", "BEDROCK_MODEL", "VISION_MODEL"):
        monkeypatch.delenv(var, raising=False)


def _settings(**kw) -> Settings:
    return Settings(**_BASE, LLM_PROVIDER="bedrock", **kw)


def test_bedrock_is_an_accepted_provider_with_its_own_model_and_vision_default():
    s = _settings(APP_ENV="dev", AWS_BEARER_TOKEN_BEDROCK=FAKE_KEY)
    assert s.llm_identity() == ("bedrock", "nvidia.nemotron-super-3-120b")
    assert s.vision_model_id() == "nvidia.nemotron-nano-12b-v2"
    s2 = _settings(
        APP_ENV="dev", AWS_BEARER_TOKEN_BEDROCK=FAKE_KEY, VISION_MODEL="google.gemma-3-12b-it"
    )
    assert s2.vision_model_id() == "google.gemma-3-12b-it"


def test_bedrock_key_required_outside_dev():
    with pytest.raises(ValidationError, match="AWS_BEARER_TOKEN_BEDROCK"):
        _settings(APP_ENV="prod")


def test_no_key_in_dev_means_mock():
    assert _settings(APP_ENV="dev").llm_identity() == ("mock", None)


def test_bedrock_client_targets_the_openai_compatible_endpoint_with_the_bedrock_key(monkeypatch):
    """Console-created Bedrock API keys only work on the OpenAI-compatible ("mantle") endpoint;
    the native Converse API answers "Operation not allowed". The MinIO keys are never sent."""
    s = _settings(APP_ENV="dev", AWS_BEARER_TOKEN_BEDROCK=FAKE_KEY, BEDROCK_REGION="ap-southeast-2")
    monkeypatch.setattr(llm_module, "settings", s)

    captured: dict = {}

    class RecordingChatOpenAI:  # other test modules may replace langchain_openai with a mock
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(llm_module, "ChatOpenAI", RecordingChatOpenAI)

    llm_module._bedrock_model("nvidia.nemotron-super-3-120b")

    assert captured["model"] == "nvidia.nemotron-super-3-120b"
    assert captured["base_url"] == "https://bedrock-mantle.ap-southeast-2.api.aws/v1"
    assert captured["api_key"] == FAKE_KEY
    assert captured["temperature"] == 0
    assert "minioadmin" not in repr(captured)


def test_bedrock_structured_output_method_is_chosen_per_model(monkeypatch):
    """Super 120B: json_schema broken on Bedrock, tool calls work. Nano VL: no tool calls."""
    s = _settings(APP_ENV="dev", AWS_BEARER_TOKEN_BEDROCK=FAKE_KEY)
    monkeypatch.setattr(llm_module, "settings", s)
    seen = {}

    class FakeChatOpenAI:  # stand-in base: other test modules may mock langchain_openai
        def __init__(self, **kwargs):
            self.extra_body = kwargs.get("extra_body")

        def with_structured_output(self, schema=None, *, method=None, **kwargs):
            seen["method"] = method
            return "structured"

    monkeypatch.setattr(llm_module, "ChatOpenAI", FakeChatOpenAI)
    model = llm_module._bedrock_model("nvidia.nemotron-super-3-120b")

    class Answer(BaseModel):
        value: str

    assert model.with_structured_output(Answer) == "structured"
    assert seen["method"] == "function_calling"
    # The vision model has no tool calls; it keeps json_schema.
    llm_module._bedrock_model("nvidia.nemotron-nano-12b-v2").with_structured_output(Answer)
    assert seen["method"] == "json_schema"
    # An explicit method still wins.
    model.with_structured_output(Answer, method="json_mode")
    assert seen["method"] == "json_mode"
    # Thinking is switched off for NVIDIA models only.
    assert model.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
    assert llm_module._bedrock_model("google.gemma-3-12b-it").extra_body is None
