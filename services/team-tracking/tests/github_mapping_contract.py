from uuid import uuid4

import pytest

from contracts.types import TeamCreate, TeamUpdate


def check_github_mapping_contract(store):
    a = store.create_team(TeamCreate(slug="github_a", label="A"), actor="test")
    b = store.create_team(TeamCreate(slug="github_b", label="B"), actor="test")
    assert store.get_github_mapping(a.id) is None
    first_a = store.reserve_github_mapping(a.id, 123, actor="admin")
    assert first_a.status == "pending"
    with pytest.raises(ValueError, match="mapping_exists"):
        store.reserve_github_mapping(a.id, 456, actor="admin")
    mapped = store.finish_github_mapping(
        a.id, 123, 77, "old", "Old", attempt_id=first_a.attempt_id, actor="admin"
    )
    renamed = store.finish_github_mapping(a.id, 123, 77, "new", "New", actor="admin")
    assert renamed.github_team_id == mapped.github_team_id
    assert renamed.version > mapped.version
    first_b = store.reserve_github_mapping(b.id, 123, actor="admin")
    with pytest.raises(ValueError, match="github_team_already_mapped"):
        store.finish_github_mapping(
            b.id, 123, 77, "new", "New", attempt_id=first_b.attempt_id, actor="admin"
        )
    with pytest.raises(ValueError, match="identity_change_forbidden"):
        store.finish_github_mapping(a.id, 123, 88, "other", "Other", actor="admin")
    store.update_team(a.id, TeamUpdate(active=False), actor="admin")
    assert store.get_github_mapping(a.id).status == "inactive"
    store.update_team(a.id, TeamUpdate(active=True), actor="admin")
    assert store.get_github_mapping(a.id).status == "inactive"
    assert store.deactivate_github_mapping(b.id, actor="admin").status == "inactive"

    retry = store.create_team(TeamCreate(slug="retry", label="Retry"), actor="test")
    first = store.reserve_github_mapping(retry.id, 123, actor="first")
    store.mark_github_mapping_retryable(retry.id, first.version, actor="first")
    released = store.get_github_mapping(retry.id)
    assert released.status == "retryable"
    with pytest.raises(ValueError, match="inactive_or_unknown_mapping"):
        store.finish_github_mapping(retry.id, 123, 99, "retry", "Retry", actor="stale")
    second = store.reserve_github_mapping(retry.id, 456, actor="second")
    assert second.organization_id == 456 and second.attempt_id != first.attempt_id
    assert second.status == "pending" and second.version > released.version
    assert second.created_by == "first" and second.updated_by == "second"
    store.mark_github_mapping_retryable(retry.id, first.version, actor="stale")
    assert store.get_github_mapping(retry.id).status == "pending"
    with pytest.raises(ValueError, match="mapping_exists"):
        store.reserve_github_mapping(retry.id, 123, actor="concurrent")
    with pytest.raises(ValueError, match="reservation_attempt_mismatch"):
        store.finish_github_mapping(
            retry.id, 456, 99, "retry", "Retry", attempt_id=first.attempt_id, actor="stale"
        )
    store.finish_github_mapping(
        retry.id, 456, 99, "retry", "Retry", attempt_id=second.attempt_id, actor="second"
    )
    store.mark_github_mapping_retryable(retry.id, second.version, actor="stale")
    assert store.get_github_mapping(retry.id).status == "active"
    with pytest.raises(ValueError, match="mapping_exists"):
        store.reserve_github_mapping(retry.id, 789, actor="other-org")

    for retire_team, github_id in ((True, 100), (False, 101)):
        retired = store.create_team(
            TeamCreate(slug=f"retired_{github_id}", label="Retired"), actor="test"
        )
        reservation = store.reserve_github_mapping(retired.id, 123, actor="admin")
        if retire_team:
            store.update_team(retired.id, TeamUpdate(active=False), actor="admin")
        else:
            store.deactivate_github_mapping(retired.id, actor="admin")
        with pytest.raises(ValueError, match="inactive_or_unknown_mapping"):
            store.finish_github_mapping(
                retired.id, 123, github_id, "retired", "Retired", attempt_id=uuid4(), actor="stale"
            )
        recorded = store.finish_github_mapping(
            retired.id,
            123,
            github_id,
            "retired",
            "Retired",
            attempt_id=reservation.attempt_id,
            actor="admin",
        )
        assert recorded.status == "inactive" and recorded.github_team_id == github_id
        with pytest.raises(ValueError, match="mapping_exists"):
            other = store.create_team(
                TeamCreate(slug=f"other_{github_id}", label="Other"), actor="test"
            )
            store.reserve_github_mapping(other.id, 123, github_team_id=github_id, actor="admin")

    adopt = store.create_team(TeamCreate(slug="adopt_after_failure", label="Adopt"), actor="test")
    rejected = store.reserve_github_mapping(adopt.id, 123, actor="admin")
    store.mark_github_mapping_retryable(adopt.id, rejected.version, actor="admin")
    adopted = store.reserve_github_mapping(adopt.id, 123, github_team_id=102, actor="admin")
    assert adopted.github_team_id == 102 and adopted.attempt_id is None
    assert (
        store.finish_github_mapping(adopt.id, 123, 102, "adopted", "Adopted", actor="admin").status
        == "active"
    )
