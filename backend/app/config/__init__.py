"""API configuration, independent of legacy workers and reading providers."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    app_name: str = Field(default="AI Read", min_length=1)
    app_host: str = Field(default="127.0.0.1", min_length=1)
    app_port: int = Field(default=8000, ge=1, le=65535)
    app_debug: bool = False
    logging_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    logging_format: Literal["console", "json"] = "console"
    app_reading_model: Literal[
        "disabled", "byok", "site-flash", "deepseek-v4-flash", "deepseek-v4-pro"
    ] = "disabled"
    bocha_api_key: SecretStr | None = None
    deepseek_api_key: SecretStr | None = None
    embedding_api_key: SecretStr | None = None
    mineru_token: SecretStr | None = None
    app_cloud_documents: bool = False
    app_http_ip_test: bool = False
    app_guest_origin: str | None = None
    app_guest_storage_mib: int = Field(default=1024, ge=1, le=1048576)
    app_daily_budget_fen: int = Field(default=0, ge=0, le=100000000)
    app_call_reserve_fen: int = Field(default=0, ge=0, le=100000000)

    @field_validator("app_guest_origin")
    @classmethod
    def origin(cls, value, info):
        import re
        from ipaddress import IPv4Address

        if info.data.get("app_http_ip_test") and value:
            address = IPv4Address(value.removeprefix("http://"))
            if (
                value != f"http://{address}"
                or not address.is_global
                or address.is_multicast
            ):
                raise ValueError("Expected a public IPv4 HTTP test origin")
            return value

        if value is not None and not re.fullmatch(
            r"https://[a-z0-9.-]+(:[0-9]{1,5})?|http://(localhost|127[.]0[.]0[.]1)(:[0-9]{1,5})?",
            value,
        ):
            raise ValueError("Expected an HTTPS origin or loopback HTTP origin")
        return value

    app_dev_auth: bool = False
    app_books_enabled: bool = False
    app_database_url: SecretStr | None = None

    @field_validator("app_database_url")
    @classmethod
    def postgres_only(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            from urllib.parse import urlsplit

            url = urlsplit(value.get_secret_value())
            if (
                url.scheme not in {"postgres", "postgresql"}
                or not url.hostname
                or not url.path.strip("/")
            ):
                raise ValueError(
                    "APP_DATABASE_URL requires a PostgreSQL host and database"
                )
            _ = url.port
        return value
