from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Built-in dev secret. Only acceptable when connectors_env == "local"; any other
# environment must override API_KEY (see verify_production_secrets), because the
# env-bootstrap auth path grants admin scope to whoever presents this value.
DEFAULT_DEV_API_KEY = "dev-api-key-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    connectors_env: Literal["local", "staging", "production"] = "local"
    # Env-bootstrap key granting admin scope. SecretStr for the same reason as
    # google_credentials_json below: a plain str prints in full on any
    # repr/diff/traceback. Only the auth factory boundary (src/api/auth.py)
    # should call .get_secret_value() on it — plus verify_production_secrets,
    # which must compare the unwrapped value (a SecretStr never compares equal
    # to a str, so comparing the wrapper would silently disable that guard).
    api_key: SecretStr = SecretStr(DEFAULT_DEV_API_KEY)
    # JSON array of consumer keys: [{"name","prefix","key_hash","scopes"?}].
    # Holds argon2 hashes rather than plaintext keys, but it is still
    # credential material, so it is SecretStr too. Only the key-store boundary
    # (src/api/deps.py) should call .get_secret_value() on it.
    consumer_keys: SecretStr = SecretStr("")
    # base64-encoded Google service-account JSON — a private key. Empty is a
    # valid running state: Google fetches then fail as SourceNotConfigured
    # (503) while the rest of the service keeps serving. This is SecretStr,
    # not str: a plain str field prints in full on any repr/diff/traceback
    # (a failing assertion once dumped a real key to a CI log). SecretStr
    # makes that structurally impossible — repr/str always render
    # "**********" — so don't revert this to str. Only the registry (the
    # boundary that hands the raw value to GoogleSource) should ever call
    # .get_secret_value() on it.
    google_credentials_json: SecretStr = SecretStr("")
    google_oauth_client_id: SecretStr = SecretStr("")
    google_oauth_client_secret: SecretStr = SecretStr("")
    google_oauth_refresh_token: SecretStr = SecretStr("")
    google_meeting_root_folder_id: str = ""
    google_meeting_admin_emails: list[str] = []
    # Optional dedicated Gmail forwarding mailbox (separate Workspace user OAuth
    # with gmail.readonly and gmail.send; isolated from the Drive meeting writer).
    google_gmail_address: str = ""
    google_gmail_oauth_client_id: SecretStr = SecretStr("")
    google_gmail_oauth_client_secret: SecretStr = SecretStr("")
    google_gmail_oauth_refresh_token: SecretStr = SecretStr("")
    max_email_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    max_email_text_chars: int = Field(default=500_000, gt=0, le=1_200_000)
    # Optional GitHub token (a fine-grained, read-only PAT). Empty is valid:
    # public repositories are fetched unauthenticated, so this is never part
    # of verify_production_secrets. SecretStr for the same reason as
    # google_credentials_json; only the registry unwraps it.
    github_read_org_id: int = Field(default=0, ge=0)
    github_read_app_id: int = Field(default=0, ge=0)
    github_read_installation_id: int = Field(default=0, ge=0)
    github_read_private_key: SecretStr = SecretStr("")
    github_token: SecretStr = SecretStr("")
    # Transport guard only. documentation-system's own clamp decides what is
    # actually stored; this just stops a pathological file becoming a huge
    # HTTP response. Deliberately set ABOVE documentation-system's
    # MAX_CONTENT_CHARS (1,000,000) so this guard never trips first — the
    # catalog's clamp must remain the authoritative one, or its "content
    # truncated" warning can never fire.
    github_oauth_enabled: bool = False
    github_oauth_client_id: SecretStr = SecretStr("")
    github_oauth_client_secret: SecretStr = SecretStr("")
    github_oauth_callback_url: str = ""
    github_oauth_webhook_secret: SecretStr = SecretStr("")
    github_oauth_vault_path: str = ""
    github_oauth_vault_key: SecretStr = SecretStr("")
    github_directory_url: str = ""
    github_directory_api_key: SecretStr = SecretStr("")

    github_admin_token: SecretStr = SecretStr("")
    github_organization_id: int = Field(default=0, ge=0)
    github_organization: str = "UTMIST"
    max_content_chars: int = Field(default=1_200_000, gt=0)
    # Metadata precheck plus a streamed byte cap for uploaded Drive media and
    # GitHub files. Missing/stale Drive size cannot bypass the stream cap.
    # Native Google editor API responses/exports are exempt.
    max_file_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    request_timeout_s: float = Field(default=30.0, gt=0)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def verify_production_secrets(settings: Settings | None = None) -> None:
    """Fail fast if a non-local environment still uses the built-in dev secret.

    Read-account credentials and the GitHub token are deliberately NOT checked here:
    a connectors service that cannot reach Drive (or private GitHub repos) is
    degraded, not broken, and must still start and serve /health so it can be
    deployed before those credentials exist.
    """
    # The optional OAuth writer may be disabled, but an enabled writer must
    # have complete configuration outside local (checked below).
    settings = settings or get_settings()
    read_app = [
        settings.github_read_org_id,
        settings.github_read_app_id,
        settings.github_read_installation_id,
        settings.github_read_private_key.get_secret_value(),
    ]
    if any(read_app):
        if not all(read_app):
            raise RuntimeError("GitHub public retrieval requires all GITHUB_READ settings")
        from google.auth.crypt import RSASigner

        try:
            RSASigner.from_string(read_app[-1])
        except (TypeError, ValueError):
            raise RuntimeError("Invalid GitHub read App private key") from None
    if settings.github_oauth_enabled:
        from urllib.parse import urlsplit
        from cryptography.fernet import Fernet

        fields = [
            settings.github_oauth_client_id.get_secret_value(),
            settings.github_oauth_client_secret.get_secret_value(),
            settings.github_oauth_callback_url,
            settings.github_oauth_webhook_secret.get_secret_value(),
            settings.github_oauth_vault_path,
            settings.github_oauth_vault_key.get_secret_value(),
            settings.github_directory_url,
            settings.github_directory_api_key.get_secret_value(),
        ]
        if not all(fields):
            raise RuntimeError("Enabled GitHub OAuth requires complete configuration")
        url = urlsplit(settings.github_oauth_callback_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path != "/github/oauth/callback"
        ):
            raise RuntimeError("GitHub callback must be a fixed HTTPS /github/oauth/callback URL")
        try:
            Fernet(settings.github_oauth_vault_key.get_secret_value().encode())
        except (ValueError, TypeError):
            raise RuntimeError("Invalid GitHub vault encryption key") from None
        if not settings.github_oauth_vault_path.startswith("/"):
            raise RuntimeError("GitHub vault path must be absolute on a persistent volume")

    fields = [settings.github_admin_token.get_secret_value(), settings.github_organization_id]
    if any(fields) and not all(fields):
        raise RuntimeError(
            "GitHub team management requires GITHUB_ADMIN_TOKEN and GITHUB_ORGANIZATION_ID"
        )
    if settings.connectors_env == "local":
        return
    insecure: list[str] = []
    if settings.api_key.get_secret_value() == DEFAULT_DEV_API_KEY:
        insecure.append("API_KEY")
    writer_fields = {
        "GOOGLE_OAUTH_CLIENT_ID": settings.google_oauth_client_id.get_secret_value(),
        "GOOGLE_OAUTH_CLIENT_SECRET": settings.google_oauth_client_secret.get_secret_value(),
        "GOOGLE_OAUTH_REFRESH_TOKEN": settings.google_oauth_refresh_token.get_secret_value(),
        "GOOGLE_MEETING_ROOT_FOLDER_ID": settings.google_meeting_root_folder_id,
        "GOOGLE_MEETING_ADMIN_EMAILS": settings.google_meeting_admin_emails,
    }
    if any(writer_fields.values()):
        insecure.extend(name for name, value in writer_fields.items() if not value)
    gmail_fields = {
        "GOOGLE_GMAIL_ADDRESS": settings.google_gmail_address.strip(),
        "GOOGLE_GMAIL_OAUTH_CLIENT_ID": settings.google_gmail_oauth_client_id.get_secret_value(),
        "GOOGLE_GMAIL_OAUTH_CLIENT_SECRET": (
            settings.google_gmail_oauth_client_secret.get_secret_value()
        ),
        "GOOGLE_GMAIL_OAUTH_REFRESH_TOKEN": (
            settings.google_gmail_oauth_refresh_token.get_secret_value()
        ),
    }
    if any(gmail_fields.values()):
        insecure.extend(name for name, value in gmail_fields.items() if not value)
    if insecure:
        raise RuntimeError(
            f"Refusing to start in connectors_env={settings.connectors_env!r}: "
            f"{', '.join(insecure)} still set to the built-in dev default. "
            "Set a strong, unique value via environment variables."
        )
