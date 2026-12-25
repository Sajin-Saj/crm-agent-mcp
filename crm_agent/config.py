"""Settings (env / .env)."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    mongo_url: str = "mongodb://localhost:27019"
    mongo_db: str = "crm_agent"
    auto_seed: bool = True
    auto_seed_if_empty: bool = True

    # "mock" = deterministic rubric planner (tests/CI); "openai" = LLM planner via LangChain ChatOpenAI
    agent_llm_provider: str = "mock"
    llm_api_key: str = ""
    llm_model: str = "openai/gpt-oss-20b"
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 60.0

    # Integrations with the other portfolio projects. Empty URL = disabled (local fallback for docs).
    askdocs_url: str = ""
    invoice_api_url: str = ""
    invoice_api_email: str = "crm-agent@example.com"
    invoice_api_password: str = "crm-agent-password"
    invoice_upload_dir: Path = Path("data/invoices")
    invoice_poll_timeout_seconds: float = 60.0
    external_timeout_seconds: float = 20.0

    # Safety limits
    max_request_chars: int = 2000
    max_untrusted_chars: int = 4000
    max_followup_chars: int = 6000


@lru_cache
def get_settings() -> Settings:
    return Settings()
