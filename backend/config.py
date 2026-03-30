from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    vcenter_host: str | None = Field(default=None, alias="VCENTER_HOST")
    vcenter_port: int = Field(default=443, alias="VCENTER_PORT")
    vcenter_user: str | None = Field(default=None, alias="VCENTER_USER")
    vcenter_pass: str | None = Field(default=None, alias="VCENTER_PASS")
    vcenter_verify_ssl: bool = Field(default=False, alias="VCENTER_VERIFY_SSL")

    vcenter_session_ttl_seconds: int = Field(default=1800, alias="VCENTER_SESSION_TTL_SECONDS")
    cache_ttl_seconds: int = Field(default=60, alias="CACHE_TTL_SECONDS")
    allow_recommendation_mutations: bool = Field(default=False, alias="ALLOW_RECOMMENDATION_MUTATIONS")

    api_prefix: str = "/api/v1"

    @property
    def has_vcenter_credentials(self) -> bool:
        return bool(self.vcenter_host and self.vcenter_user and self.vcenter_pass)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
