from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PrilavokCurrency = Literal["RUB", "UZS", "MAD", "EUR", "USD"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    google_service_account_file: str = ""
    google_sheets_timeout_seconds: float = 10.0
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_endpoint_url: str = ""
    s3_public_base_url: str = ""
    test_db_name: str = ""
    prilavok_enabled: bool = False
    prilavok_service_token: SecretStr = SecretStr("")
    prilavok_s3_bucket: str = ""
    prilavok_market_currencies: dict[int, PrilavokCurrency] = Field(default_factory=dict)


settings = Settings()
