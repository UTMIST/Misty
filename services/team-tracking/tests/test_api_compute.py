from compute_cases import check_compute_access, moving_clock
from conftest import build_seed_role_kinds
from src.storage import in_memory
from src.storage.in_memory import InMemoryStorageAdapter


def test_compute_access(monkeypatch):
    check_compute_access(
        InMemoryStorageAdapter(seed_role_kinds=build_seed_role_kinds()),
        moving_clock(monkeypatch, in_memory),
    )
