from uuid import uuid4
from contracts.types import PersonCreate, PersonIdentifierCreate


def check_github_identity_contract(store):
    import pytest

    generation = uuid4()

    person = store.create_person(
        PersonCreate(display_name="One", primary_email="one@utmist.ca"), actor="test"
    )
    other = store.create_person(
        PersonCreate(display_name="Two", primary_email="two@utmist.ca"), actor="test"
    )
    store.create_person_identifier(
        person.id, PersonIdentifierCreate(provider="discord", external_id="123"), actor="test"
    )
    store.create_person_identifier(
        other.id, PersonIdentifierCreate(provider="discord", external_id="456"), actor="test"
    )
    store.create_person_identifier(
        person.id,
        PersonIdentifierCreate(provider="github", external_id="old-unverified"),
        actor="test",
    )
    assert store.get_verified_github(person.id) is None
    store.set_verified_github(
        person.id, "123", 77, "first", generation=generation, actor="connector"
    )
    assert (
        store.set_verified_github(
            person.id, "123", 77, "renamed", generation=generation, actor="connector"
        ).login
        == "renamed"
    )
    with pytest.raises(ValueError, match="already_linked"):
        store.set_verified_github(
            other.id, "456", 77, "renamed", generation=generation, actor="connector"
        )
    with pytest.raises(ValueError, match="unlink_before"):
        store.set_verified_github(
            person.id, "123", 88, "different", generation=generation, actor="connector"
        )
    with pytest.raises(ValueError, match="binding_changed"):
        store.set_verified_github(
            person.id, "456", 77, "renamed", generation=generation, actor="connector"
        )
    store.unlink_verified_github(person.id, generation=generation, actor="connector")
    assert store.get_verified_github(person.id) is None
    assert (
        store.set_verified_github(
            other.id, "456", 77, "renamed", generation=generation, actor="connector"
        ).github_id
        == 77
    )

    with pytest.raises(ValueError, match="github_generation_retired"):
        store.set_verified_github(
            person.id, "123", 77, "too-late", generation=generation, actor="delayed-write"
        )

    store.unlink_verified_github(other.id, generation=generation, actor="connector")
    newer = uuid4()
    store.set_verified_github(
        person.id, "123", 77, "reconnected", generation=newer, actor="connector"
    )
    with pytest.raises(ValueError, match="github_generation_retired"):
        store.set_verified_github(
            person.id, "123", 77, "stale", generation=generation, actor="delayed-write"
        )
    store.unlink_verified_github(person.id, generation=generation, actor="delayed-delete")
    assert store.get_verified_github(person.id).generation == newer

    replacement = uuid4()
    store.set_verified_github(
        person.id, "123", 77, "replacement", generation=replacement, actor="connector"
    )
    with pytest.raises(ValueError, match="github_generation_retired"):
        store.set_verified_github(
            person.id, "123", 77, "stale", generation=newer, actor="delayed-write"
        )
    store.unlink_verified_github(person.id, generation=newer, actor="delayed-delete")
    assert store.get_verified_github(person.id).generation == replacement

    # Cleanup can arrive before the first verification write for a generation.
    never_written = uuid4()
    store.unlink_verified_github(person.id, generation=never_written, actor="connector")
    with pytest.raises(ValueError, match="github_generation_retired"):
        store.set_verified_github(
            person.id, "123", 77, "stale", generation=never_written, actor="delayed-write"
        )
    store.unlink_verified_github(person.id, generation=replacement, actor="connector")
    assert store.get_verified_github(person.id) is None
