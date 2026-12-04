from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The built-in dev secret for the gateway's OUTBOUND team-tracking key. Only
# acceptable when gateway_env == "local"; any other environment must override
# DIRECTORY_API_KEY with the real issued key (see verify_production_secrets).
DEFAULT_DEV_API_KEY = "dev-api-key-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str = "postgresql+psycopg://gateway:dev_password@localhost:5435/gateway"

    # NOTE: there is deliberately no inbound `api_key` here. Every other service
    # carries one to feed platform_auth's env-bootstrap path; the gateway does
    # not, because that path grants ADMIN_SCOPE and this is the only service
    # reachable from the internet. See src/api/auth.py for the full reasoning.

    # Outbound: the gateway's own team-tracking key (scoped identifiers:read).
    # SecretStr, not str: a plain str field prints in full on any repr/diff/
    # traceback, and this is a live credential for the private directory.
    # SecretStr makes that structurally impossible — repr/str always render
    # "**********" — so don't revert this to str. Only the two boundaries that
    # must see the raw value (verify_production_secrets below, and
    # src/api/deps.py building the outbound header) call .get_secret_value().
    directory_base_url: str = "http://localhost:8000"
    directory_api_key: SecretStr = SecretStr(DEFAULT_DEV_API_KEY)
    email_login_enabled: bool = False
    verification_base_url: str = "http://localhost:8003"
    verification_api_key: SecretStr = SecretStr(DEFAULT_DEV_API_KEY)

    # MCP endpoint (/mcp). Off by default so the code can merge before rollout;
    # while off, /mcp is not mounted at all and answers 404. The doc_ key is
    # outbound to documentation-system and must carry only docs:read and
    # act-as-user, never docs:read:all.
    mcp_enabled: bool = False
    doc_base_url: str = "http://localhost:8001"
    doc_api_key: SecretStr = SecretStr(DEFAULT_DEV_API_KEY)

    gateway_env: Literal["local", "staging", "production"] = "local"

    # An authenticated ingress supplies the original client address over TLS.
    trust_proxy_headers: bool = False
    gateway_ingress_secret: SecretStr = SecretStr("")
    login_status_per_minute: int = Field(default=600, ge=1, le=10000)
    edge_requests_per_minute: int = Field(default=1200, ge=120, le=20000)

    @model_validator(mode="after")
    def require_ingress_secret(self):
        if self.trust_proxy_headers:
            secret = self.gateway_ingress_secret.get_secret_value()
            if len(secret) < 32 or not all("!" <= c <= "~" for c in secret):
                raise ValueError(
                    "TRUST_PROXY_HEADERS requires a strong ASCII GATEWAY_INGRESS_SECRET"
                )
        return self

    @model_validator(mode="after")
    def status_capacity_has_edge_headroom(self):
        if self.edge_requests_per_minute < self.login_status_per_minute + 120:
            raise ValueError(
                "EDGE_REQUESTS_PER_MINUTE must exceed LOGIN_STATUS_PER_MINUTE by at least 120"
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def verify_production_secrets(settings: Settings | None = None) -> None:
    """Fail fast if a non-local environment is still using built-in dev secrets.

    Called from create_app(), so a misconfigured deploy dies at startup rather
    than on the first request that needs the directory.
    """
    settings = settings or get_settings()
    if settings.gateway_env == "local":
        return
    insecure: list[str] = []
    # .get_secret_value() is required: SecretStr never compares equal to a str,
    # so `settings.directory_api_key == DEFAULT_DEV_API_KEY` would silently be
    # False forever and this guard would stop firing without any test noticing.
    # tests/test_config.py pins exactly that.
    secret = settings.directory_api_key.get_secret_value().strip()
    if not secret or secret == DEFAULT_DEV_API_KEY:
        insecure.append("DIRECTORY_API_KEY")
    if settings.email_login_enabled:
        verification_secret = settings.verification_api_key.get_secret_value().strip()
        if not verification_secret or verification_secret == DEFAULT_DEV_API_KEY:
            insecure.append("VERIFICATION_API_KEY")
        if not settings.verification_base_url.strip():
            insecure.append("VERIFICATION_BASE_URL")
    if settings.mcp_enabled:
        doc_secret = settings.doc_api_key.get_secret_value().strip()
        if not doc_secret or doc_secret == DEFAULT_DEV_API_KEY:
            insecure.append("DOC_API_KEY")
        if not settings.doc_base_url.strip():
            insecure.append("DOC_BASE_URL")
    if insecure:
        raise RuntimeError(
            f"Refusing to start in gateway_env={settings.gateway_env!r}: "
            f"{', '.join(insecure)} is blank or still set to the built-in dev default. "
            "Set a strong, unique value via environment variables."
        )
