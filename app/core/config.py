import os
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central configuration loaded from environment variables or the .env file.
    All secrets (API keys, DB passwords) MUST be provided via environment variables
    and never hardcoded in source code.
    """

    # --- Security ---
    ADMIN_API_KEY: str
    # Comma-separated list of allowed CORS origins.
    # Example: "https://dashboard.example.com,https://admin.example.com"
    # Set to "*" ONLY during local development — never in production.
    ALLOWED_ORIGINS: str = ""

    # --- Upload retention ---
    # How many days before uploaded PDFs are deleted on server startup.
    UPLOAD_RETENTION_DAYS: int = 90

    # --- PostgreSQL ---
    POSTGRES_USER: str = "governance_user"
    POSTGRES_PASSWORD: str
    POSTGRES_DB: str = "governance_db"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: str = "5432"
    POSTGRES_SSL: str | None = None

    # --- LLM Provider ---
    # Supported values: "openai" | "anthropic" | "gemini" | "nvidia"
    LLM_PROVIDER: str = "openai"
    OPENAI_API_KEY: str | None = None
    OPENAI_MODEL: str = "gpt-4o"
    ANTHROPIC_API_KEY: str | None = None
    ANTHROPIC_MODEL: str = "claude-3-5-sonnet-20240620"
    GEMINI_API_KEY: str | None = None
    NVIDIA_API_KEY: str | None = None
    NVIDIA_MODEL: str = "z-ai/glm-5.2"

    # --- AI Harness: LangSmith ---
    # Enable by setting LANGCHAIN_TRACING_V2=true and providing LANGCHAIN_API_KEY.
    # LangSmith traces every LLM call: inputs, outputs, latency, and token costs.
    LANGCHAIN_TRACING_V2: str = "true"
    LANGCHAIN_API_KEY: str | None = None
    LANGCHAIN_PROJECT: str = "governance-ai-pipeline"

    # --- AI Harness: MLflow ---
    # Used for experiment tracking and model lineage alongside LangSmith.
    MLFLOW_TRACKING_URI: str = "http://localhost:5000"

    # --- Cache settings ---
    HF_HOME: str | None = None
    TORCH_HOME: str | None = None

    # --- Logging ---
    # LOG_FORMAT: "json" (production) or "text" (local dev, default)
    LOG_FORMAT: str = "json"
    LOG_LEVEL: str = "INFO"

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
        AsyncPostgresSaver. Adds SSL, connection timeout, and TCP keepalives
        to prevent Neon serverless from silently dropping idle connections
        between the /workflows/start and /workflows/{id}/pending-proposal calls.
        """
        from urllib.parse import quote_plus
        encoded_password = quote_plus(self.POSTGRES_PASSWORD)
        url = (
            f"postgresql://{self.POSTGRES_USER}:{encoded_password}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
            f"?sslmode=require"
            f"&connect_timeout=10"
            f"&keepalives=1"
            f"&keepalives_idle=30"
            f"&keepalives_interval=5"
            f"&keepalives_count=3"
        )
        return url

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


settings = Settings()
