import logging
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from contracts.groups import GroupProvider
from contracts.storage import StorageAdapter
from src.config import Settings, get_settings
from src.providers.google_groups import GoogleGroupsProvider
from src.storage.postgres import PostgresStorageAdapter


def _omit_sql_debug_rows(record: logging.LogRecord) -> bool:
    # SQLAlchemy's hide_parameters covers bindings, but DEBUG logs also print result rows.
    return record.levelno > logging.DEBUG


@lru_cache(maxsize=1)
def _default_engine() -> Engine:
    engine = create_engine(
        get_settings().database_url.get_secret_value(),
        future=True,
        pool_pre_ping=True,
        logging_name="team_tracking_api",
        hide_parameters=True,
    )
    engine.logger.addFilter(_omit_sql_debug_rows)
    return engine


def get_storage() -> StorageAdapter:
    """FastAPI dependency: return the process-wide storage adapter.

    Tests override this to inject InMemoryStorageAdapter via
    app.dependency_overrides[get_storage] = lambda: adapter.
    """
    return PostgresStorageAdapter(_default_engine())


def build_group_provider(settings: Settings) -> GroupProvider | None:
    """The Google Groups provider, or None when it is not configured."""
    if not all(settings.google_groups_fields().values()):
        return None
    return GoogleGroupsProvider(
        customer_id=settings.google_groups_customer_id,
        domain=settings.google_groups_domain,
        client_id=settings.google_oauth_client_id,
        client_secret=settings.google_oauth_client_secret.get_secret_value(),
        refresh_token=settings.google_oauth_refresh_token.get_secret_value(),
    )


@lru_cache(maxsize=1)
def _default_group_provider() -> GroupProvider | None:
    return build_group_provider(get_settings())


def get_group_provider() -> GroupProvider | None:
    """FastAPI dependency: process-wide group provider, None when unconfigured.
    Tests override via app.dependency_overrides[get_group_provider]."""
    return _default_group_provider()


@lru_cache(maxsize=1)
def get_github_teams():
    from src.providers.github_teams import HttpGitHubTeamsClient

    s = get_settings()
    return HttpGitHubTeamsClient(
        url=s.connectors_url,
        key=s.connectors_api_key.get_secret_value(),
        organization_id=s.github_organization_id,
    )


@lru_cache(maxsize=1)
def get_github_memberships():
    from src.providers.github_teams import HttpGitHubMembershipsClient

    settings = get_settings()
    return HttpGitHubMembershipsClient(
        url=settings.connectors_url,
        key=settings.github_membership_connectors_key.get_secret_value(),
    )
