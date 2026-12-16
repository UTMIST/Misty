from conftest import build_seed_role_kinds
from recruitment_cases import check_recruitment_access
from src.storage.in_memory import InMemoryStorageAdapter


def test_recruitment_access(utc_membership_date):
    check_recruitment_access(
        InMemoryStorageAdapter(seed_role_kinds=build_seed_role_kinds()), utc_membership_date
    )
