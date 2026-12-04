from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    redis_connect_timeout: float = Field(default=0.5, ge=0.05, le=10)
    redis_operation_timeout: float = Field(default=0.5, ge=0.05, le=10)
    redis_url: str = "redis://127.0.0.1:28379/0"
    redis_namespace: str = "campusrush:v1"
    outbox_enabled: bool = False
    cache_enabled: bool = False
    rate_limit_enabled: bool = False
    cache_ttl_ms: int = Field(default=30000, ge=100, le=3600000)
    cache_jitter_ms: int = Field(default=5000, ge=0, le=60000)
    cache_wait_ms: int = Field(default=1500, ge=10, le=10000)
    rate_user_limit: int = Field(default=20, ge=1)
    rate_ip_enforced: bool = True  # Legacy compatibility; standard profile uses audit-only IP
    rate_ip_limit: int = Field(default=200, ge=1)
    rate_window_ms: int = Field(default=10000, ge=100)
    optimized_http: bool = False
    diagnostics_enabled: bool = False
    diagnostics_log_dir: str = "work/phase2/requests"
    database_url: str
    jwt_secret: str = Field(min_length=32)
    jwt_expiry_minutes: int = Field(default=60, ge=1, le=1440)
    db_application_name: str = "campusrush-api"
    db_pool_size: int = Field(default=20, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_pool_timeout: int = Field(default=5, ge=1)
    db_statement_timeout_ms: int = Field(default=10000, ge=100)
    db_lock_timeout_ms: int = Field(default=5000, ge=100)

    @field_validator("database_url")
    @classmethod
    def postgres_only(cls, value: str) -> str:
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("CampusRush requires PostgreSQL with psycopg")
        return value

    @field_validator("jwt_secret")
    @classmethod
    def no_placeholder_secret(cls, value: str) -> str:
        if value.startswith("replace-"):
            raise ValueError("Generate JWT_SECRET before starting the application")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
