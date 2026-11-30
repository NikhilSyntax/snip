from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central place for application configuration.

    All four values must be supplied through environment variables
    or the .env file. Missing values will cause a validation error.
    """

    # SMTP settings for sending emails
    smtp_host: str
    smtp_port: int

    # Mailpit does not require authentication,
    # so these two settings are optional.
    smtp_user: str | None = None
    smtp_password: str | None = None

    # The sender address displayed in outgoing emails
    mail_from: str

    app_name: str
    base_url: str
    database_url: str
    redis_url: str
    allow_private_webhooks: bool = False
    # Comma-separated proxy IPs or CIDRs (e.g. "10.0.0.0/8,172.16.0.0/12" or "*")
    # whose X-Forwarded-For headers are trusted for client IP rate limiting.
    trusted_proxies: str = ""

    @property
    def trusted_proxy_entries(self) -> set[str]:
        """Parse comma-separated TRUSTED_PROXIES into trimmed non-empty entries."""
        return {
            entry.strip() for entry in self.trusted_proxies.split(",") if entry.strip()
        }

    # Tell Pydantic Settings to read the .env file.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


# Create one settings object for the application to reuse.
settings = Settings()
