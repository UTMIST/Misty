from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

from pydantic import SecretStr

from src.api import deps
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
