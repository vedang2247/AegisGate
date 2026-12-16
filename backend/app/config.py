from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "AegisGate"
    environment: str = "dev"
    database_url: str = "postgresql+asyncpg://aegis:aegis_dev_pass@localhost:5432/aegisgate"
    checkpoint_database_url: str | None = None
    mock_llm: bool = True
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _derive_checkpoint_url(self) -> "Settings":
        if not self.checkpoint_database_url:
            base = self.database_url
            if "+asyncpg" in base:
                self.checkpoint_database_url = base.replace("+asyncpg", "", 1)
            elif "+psycopg" in base:
                self.checkpoint_database_url = base.replace("+psycopg", "", 1)
            else:
                self.checkpoint_database_url = base
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
