from decimal import Decimal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_VALID_APP_ENVS = frozenset({"dev", "test", "staging", "prod"})
_VALID_LLM_PROVIDERS = frozenset({"openai", "anthropic", "nvidia", "bedrock", "mock"})
_PROVIDER_KEY_ATTR: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "bedrock": "AWS_BEARER_TOKEN_BEDROCK",
}
_PROVIDER_MODEL_ATTR: dict[str, str] = {
    "openai": "OPENAI_MODEL",
    "anthropic": "ANTHROPIC_MODEL",
    "nvidia": "NVIDIA_MODEL",
    "bedrock": "BEDROCK_MODEL",
}


class Settings(BaseSettings):
    """
    Central configuration loaded from environment variables or the .env file.
    All secrets (API keys, DB passwords) MUST be provided via environment variables
    and never hardcoded in source code.
    """

    # --- Application ---
    APP_ENV: str = "dev"
    APP_VERSION: str = "1.1.0"
    STARTUP_DB_TIMEOUT_SECONDS: int = 15

    # --- Security ---
    BOOTSTRAP_ADMIN_API_KEY: str | None = None
    # Comma-separated list of allowed CORS origins.
    # Example: "https://dashboard.example.com,https://admin.example.com"
    # Set to "*" ONLY during local development — never in production.
    ALLOWED_ORIGINS: str = ""

    # --- Upload retention ---
    # How many days before uploaded PDFs are deleted on server startup.
    UPLOAD_RETENTION_DAYS: int = 90

    # --- Submissions & ingestion (M04) ---
    MAX_FILE_BYTES: int = 25 * 1024 * 1024
    MAX_FILE_PAGES: int = 300
    MAX_FILES_PER_SUBMISSION: int = 50
    MAX_SUBMISSION_PAGES: int = 400
    IMAGE_MIN_SIDE_PX: int = 800
    PRESIGNED_URL_EXPIRY_SECONDS: int = 3600
    # Dev-only direct multipart upload (streams to object storage, never local disk).
    ENABLE_LOCAL_UPLOAD: bool = False
    # Passwordless per-role quick-login (D-061). Off unless explicitly enabled AND APP_ENV=dev,
    # so a deployment that forgets to set APP_ENV never hands out ADMIN keys.
    ENABLE_DEV_LOGIN: bool = False
    # Where the ingestion worker downloads files while validating them; always cleaned up.
    WORKER_TEMP_DIR: str = "uploads/"

    # --- Document splitter (M05) ---
    # LLM page-type answers below this confidence become UNKNOWN.
    SPLITTER_MIN_CONFIDENCE: Decimal = Decimal("0.60")
    SPLITTER_LLM_BATCH_PAGES: int = 10
    SPLITTER_LLM_MAX_CHARS_PER_PAGE: int = 2000

    # --- Transaction classifier (M07) ---
    CLASSIFIER_BATCH_SIZE: int = 50
    # LLM labels below this confidence are stored as UNCLASSIFIED.
    CLASSIFIER_MIN_CONFIDENCE: Decimal = Decimal("0.70")

    # --- Policy profiles (M11) ---
    # Directory of lender policy profile YAML files, loaded and snapshotted at startup.
    POLICY_PROFILES_DIR: str = "policies/profiles"

    # --- PostgreSQL ---
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_DB: str
    POSTGRES_HOST: str
    POSTGRES_PORT: str
    POSTGRES_SSL: str | None = None

    # --- LLM Provider ---
    # Supported values: "openai" | "anthropic" | "nvidia" | "bedrock" | "mock" (mock: dev/test)
    LLM_PROVIDER: str = "openai"
    OPENAI_API_KEY: str | None = None
    OPENAI_MODEL: str = "gpt-4o"
    ANTHROPIC_API_KEY: str | None = None
    ANTHROPIC_MODEL: str = "claude-sonnet-5-5"
    NVIDIA_API_KEY: str | None = None
    NVIDIA_MODEL: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    # Amazon Bedrock (D-073): a Bedrock API key, sent as a bearer token to Bedrock's
    # OpenAI-compatible endpoint. Its own region so it never collides with AWS_REGION (storage).
    AWS_BEARER_TOKEN_BEDROCK: str | None = None
    BEDROCK_REGION: str = "us-east-1"
    BEDROCK_MODEL: str = "nvidia.nemotron-super-3-120b"
    LLM_TIMEOUT_SECONDS: int = 120
    LLM_MAX_RETRIES: int = 3
    ENABLE_VISION: bool = True
    VISION_MODEL: str | None = None
    VISION_RENDER_DPI: int = 200
    # Parallel vision calls per submission (pages are still rendered one at a time).
    VISION_MAX_CONCURRENCY: int = 4
    VISION_MIN_CONFIDENCE: Decimal = Decimal("0.70")

    # --- AI Harness: LangSmith ---
    # Enable by setting LANGCHAIN_TRACING_V2=true and providing LANGCHAIN_API_KEY.
    # LangSmith traces every LLM call: inputs, outputs, latency, and token costs.
    # Off by default (D-026): traces contain borrower document text. Enable only with
    # synthetic data (R-17).
    LANGCHAIN_TRACING_V2: str = "false"
    LANGCHAIN_API_KEY: str | None = None
    LANGCHAIN_PROJECT: str = "governance-ai-pipeline"

    # --- AI Harness: MLflow ---
    # Used for experiment tracking and model lineage alongside LangSmith.
    MLFLOW_TRACKING_URI: str = "http://127.0.0.1:5000"

    # --- Cache settings ---
    HF_HOME: str | None = None
    TORCH_HOME: str | None = None

    # --- Logging ---
    # LOG_FORMAT: "json" (production) or "text" (local dev, default)
    LOG_FORMAT: str = "json"
    LOG_LEVEL: str = "INFO"

    # --- Webhooks & Rate Limits ---
    WEBHOOK_URL: str | None = None
    WEBHOOK_SECRET: str | None = None
    RATE_LIMIT_CREATE_APPLICATION: str = "30/minute"
    RATE_LIMIT_UPLOAD: str = "20/minute"
    RATE_LIMIT_COMPLETE: str = "20/minute"
    RATE_LIMIT_DECISION: str = "30/minute"
    RATE_LIMIT_READ: str = "120/minute"
    RATE_LIMIT_DEV_LOGIN: str = "10/minute"

    # --- S3 / MinIO Configuration ---
    AWS_ACCESS_KEY_ID: str
    AWS_SECRET_ACCESS_KEY: str
    AWS_REGION: str
    S3_ENDPOINT_URL: str | None = None
    S3_BUCKET_NAME: str

    # --- Celery Configuration ---
    CELERY_BROKER_URL: str = "sqla+sqlite:///celery_broker.sqlite"
    CELERY_RESULT_BACKEND: str = "db+sqlite:///celery_backend.sqlite"

    # --- Evaluation Harness (M15) ---
    EVAL_DATABASE_URL: str | None = None

    @property
    def dev_login_enabled(self) -> bool:
        """Quick-login needs both the explicit opt-in and APP_ENV=dev (D-061)."""
        return self.ENABLE_DEV_LOGIN and self.APP_ENV == "dev"

    @property
    def async_database_url(self) -> str:
        from urllib.parse import quote_plus

        encoded_password = quote_plus(self.POSTGRES_PASSWORD)
        url = (
            f"postgresql+psycopg://{self.POSTGRES_USER}:{encoded_password}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )
        if self.POSTGRES_SSL:
            url += f"?sslmode={self.POSTGRES_SSL}"
        return url

    @property
    def sync_database_url(self) -> str:
        from urllib.parse import quote_plus

        encoded_password = quote_plus(self.POSTGRES_PASSWORD)
        url = (
            f"postgresql://{self.POSTGRES_USER}:{encoded_password}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )
        if self.POSTGRES_SSL:
            url += f"?sslmode={self.POSTGRES_SSL}"
        return url

    @property
    def langgraph_database_url(self) -> str:
        """
        Psycopg connection string specifically tuned for LangGraph's
        AsyncPostgresSaver with SSL, connection timeout, and TCP keepalives
        to prevent serverless connection drops between pause and decision resume.
        """
        from urllib.parse import quote_plus

        encoded_password = quote_plus(self.POSTGRES_PASSWORD)
        # Defaults to `require` (Neon/managed Postgres) but honours an explicit POSTGRES_SSL,
        # e.g. `disable` for the docker-compose `db` service, which has no SSL. Previously this
        # was hard-coded, so outside dev the app refused to start against the local db.
        sslmode = self.POSTGRES_SSL or "require"
        url = (
            f"postgresql://{self.POSTGRES_USER}:{encoded_password}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
            f"?sslmode={sslmode}"
            f"&connect_timeout=10"
            f"&keepalives=1"
            f"&keepalives_idle=30"
            f"&keepalives_interval=5"
            f"&keepalives_count=3"
        )
        return url

    @model_validator(mode="after")
    def _validate_runtime_settings(self) -> "Settings":
        self.APP_ENV = self.APP_ENV.strip().lower()
        if self.APP_ENV not in _VALID_APP_ENVS:
            raise ValueError(
                f"Invalid APP_ENV '{self.APP_ENV}'. "
                f"Must be one of: {', '.join(sorted(_VALID_APP_ENVS))}."
            )

        self.LLM_PROVIDER = self.LLM_PROVIDER.strip().lower()
        if self.LLM_PROVIDER not in _VALID_LLM_PROVIDERS:
            raise ValueError(
                f"Invalid LLM_PROVIDER '{self.LLM_PROVIDER}'. "
                f"Must be one of: {', '.join(sorted(_VALID_LLM_PROVIDERS))}."
            )

        is_dev_or_test = self.APP_ENV in {"dev", "test"}
        if self.LLM_PROVIDER == "mock":
            if not is_dev_or_test:
                raise ValueError(
                    "LLM_PROVIDER='mock' is permitted only when APP_ENV is 'dev' or 'test'."
                )
            return self

        key_attr = _PROVIDER_KEY_ATTR[self.LLM_PROVIDER]
        if not is_dev_or_test and not getattr(self, key_attr):
            raise ValueError(
                f"{key_attr} is required when LLM_PROVIDER='{self.LLM_PROVIDER}' "
                f"and APP_ENV='{self.APP_ENV}'."
            )
        return self

    def llm_identity(self) -> tuple[str, str | None]:
        """Return (provider, model_id) for audit and observability; ('mock', None) in mock mode."""
        provider = self.LLM_PROVIDER.lower()
        if provider == "mock":
            return ("mock", None)
        key_attr = _PROVIDER_KEY_ATTR.get(provider)
        if key_attr and not getattr(self, key_attr):
            return ("mock", None)
        model_attr = _PROVIDER_MODEL_ATTR.get(provider)
        return (provider, getattr(self, model_attr) if model_attr else None)

    def vision_model_id(self) -> str | None:
        """Return resolved vision-capable model id for the active provider, or None in mock."""
        provider = self.LLM_PROVIDER.lower()
        if not self.ENABLE_VISION or provider == "mock":
            return None
        key_attr = _PROVIDER_KEY_ATTR.get(provider)
        if key_attr and not getattr(self, key_attr):
            return None
        if self.VISION_MODEL:
            return self.VISION_MODEL.strip() or None
        default_vision: dict[str, str] = {
            "openai": "gpt-4o",
            "anthropic": self.ANTHROPIC_MODEL,
            "nvidia": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "bedrock": "nvidia.nemotron-nano-12b-v2",
        }
        return default_vision.get(provider)

    WEBHOOK_URL: str | None = None
    WEBHOOK_SECRET: str | None = None

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
