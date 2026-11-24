import pytest

from atlas.ssh_lifecycle import ProcessOutputAccess


def test_process_access_is_bound_to_authority_and_run():
    access = ProcessOutputAccess("authority-a", "run-a")

    assert access.allows(authority_id="authority-a", run_id="run-a")
    assert not access.allows(authority_id="authority-b", run_id="run-a")
    assert not access.allows(authority_id="authority-a", run_id="run-b")
    assert not access.allows(authority_id="authority-a", run_id=None)


def test_handoff_remains_in_the_owning_conversation():
    access = ProcessOutputAccess("authority-a", "run-a", "conversation-a")
    access.handoff(authority_id="authority-a", run_id="run-a", conversation_id="conversation-a")

    assert access.owner_run_id is None
    assert access.allows(authority_id="authority-a", run_id="run-b", conversation_id="conversation-a")
    assert not access.allows(authority_id="authority-a", run_id="run-a")
    assert not access.allows(authority_id="authority-a", run_id="run-b", conversation_id="conversation-b")


def test_only_current_owner_can_handoff_once():
    access = ProcessOutputAccess("authority-a", "run-a", "conversation-a")

    with pytest.raises(PermissionError, match="owning run"):
        access.handoff(authority_id="authority-a", run_id="run-b", conversation_id="conversation-a")
    with pytest.raises(PermissionError, match="owning conversation"):
        access.handoff(authority_id="authority-a", run_id="run-a", conversation_id="conversation-b")

    access.handoff(authority_id="authority-a", run_id="run-a", conversation_id="conversation-a")
    with pytest.raises(PermissionError, match="owning run"):
        access.handoff(authority_id="authority-a", run_id="run-a", conversation_id="conversation-a")


def test_wrong_authority_cannot_handoff():
    access = ProcessOutputAccess("authority-a", "run-a", "conversation-a")

    with pytest.raises(PermissionError, match="different authority"):
        access.handoff(authority_id="authority-b", run_id="run-a", conversation_id="conversation-a")
