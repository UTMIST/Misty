import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr

from contracts.github_oauth import GitHubOAuthError

from src.api import deps
from src.api.app import create_app
from src.sources import github_vault


def test_concurrent_cold_requests_use_one_linking_service(monkeypatch):
    start = Barrier(5, timeout=3)
    release = Event()
    building = Event()
    constructed = []

    def vault(*args):
        constructed.append(object())
        building.set()
        assert release.wait(3)
        return constructed[-1]

    monkeypatch.setattr(github_vault, "GitHubVault", vault)
    monkeypatch.setattr(
        deps,
        "get_settings",
        lambda: SimpleNamespace(
            github_oauth_enabled=True,
            github_oauth_vault_path="unused",
            github_oauth_vault_key=SecretStr("fake"),
            github_oauth_client_id=SecretStr("fake"),
            github_oauth_client_secret=SecretStr("fake"),
            github_oauth_callback_url="https://example.test",
            github_directory_url="https://directory.example.test",
            github_directory_api_key=SecretStr("fake"),
        ),
    )

    def request():
        start.wait()
        return deps.get_github_linking()

    deps._github_linking.cache_clear()
    try:
        with ThreadPoolExecutor(4) as pool:
            requests = [pool.submit(request) for _ in range(4)]
            try:
                start.wait()
                assert building.wait(3)
            finally:
                release.set()
            first, *remaining = [r.result(timeout=3) for r in requests]
        assert len(constructed) == 1
        assert all(service is first for service in remaining)
    finally:
        deps._github_linking.cache_clear()


@pytest.mark.parametrize("writable", [True, False])
def test_enabled_app_checks_runtime_vault_before_serving_health(monkeypatch, tmp_path, writable):
    path = tmp_path / "vault.sqlite"
    settings = {
        "GITHUB_OAUTH_ENABLED": "true",
        "GITHUB_OAUTH_CLIENT_ID": "fake",
        "GITHUB_OAUTH_CLIENT_SECRET": "fake",
        "GITHUB_OAUTH_CALLBACK_URL": "https://example.test/github/oauth/callback",
        "GITHUB_OAUTH_WEBHOOK_SECRET": "fake",
        "GITHUB_OAUTH_VAULT_PATH": str(path),
        "GITHUB_OAUTH_VAULT_KEY": Fernet.generate_key().decode(),
        "GITHUB_DIRECTORY_URL": "https://directory.example.test",
        "GITHUB_DIRECTORY_API_KEY": "fake",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    deps._github_linking.cache_clear()
    try:
        app = create_app()
        assert not path.exists()
        if writable:
            with TestClient(app) as client:
                assert client.get("/health").status_code == 200
                assert path.is_file()
                with deps.get_github_linking().vault.transaction() as tx:
                    assert tx.get("startup_write_probe") is None
        else:

            def read_only(*args):
                raise sqlite3.OperationalError("attempt to write a readonly database")

            monkeypatch.setattr(github_vault.VaultTransaction, "set", read_only)
            with pytest.raises(GitHubOAuthError, match="vault_unavailable"):
                with TestClient(app):
                    pytest.fail("startup accepted an unwritable vault")
    finally:
        deps._github_linking.cache_clear()
