from recruitment_cases import check_recruitment_access
from src.storage.in_memory import InMemoryStorageAdapter


def test_recruitment_access():
    check_recruitment_access(InMemoryStorageAdapter())
