"""Per-resource remote access policy semantics (DSH remoteAccess D1/D2).

These are unit tests over the framework-free module; the real HTTP/WS loopback
matrix lives in ``test_remote_access_loopback.py``.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from atlas import remote_access as ra

pytestmark = pytest.mark.unit


class StaticPolicy:
    def __init__(self, bindings, explain=None):
        self._bindings = tuple(bindings)
        self._explain = explain
        self.calls = 0

    def bindings(self, principal):
        self.calls += 1
        return self._bindings

    def explain(self, request):
        return self._explain(request) if callable(self._explain) else self._explain


def _binding(kind, resource_id, actions, condition=None):
    return ra.RemoteAccessBinding(
        ra.RemoteAccessRole(f"{kind}-role", kind, tuple(actions)),
        {"kind": kind, "id": resource_id},
        condition,
    )


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    yield
    ra._reset_state_for_tests()


def test_owner_and_follow_are_always_allowed():
    assert ra.decide(
        principal={"kind": "owner"}, action="conversations/read",
        resources=[{"kind": "session", "id": "any"}],
    ).kind == "allow"
    assert ra.decide(
        principal={"kind": "mobile"}, action=ra.FOLLOW_ACTION,
        resources=[{"kind": "global"}],
    ).kind == "allow"


def test_missing_policy_is_no_allow():
    decision = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}],
    )
    assert decision.kind == "deny"
    assert decision.reason == "no-allow"


def test_binding_must_match_resource_and_action():
    policy = StaticPolicy([_binding("session", "a", ["conversations/read"])])
    dispose = ra.register_policy("mobile", policy)

    allowed = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}],
    )
    wrong_action = ra.decide(
        principal={"kind": "mobile"}, action="conversations/write",
        resources=[{"kind": "session", "id": "a"}],
    )
    wrong_resource = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "b"}],
    )
    assert allowed.kind == "allow"
    assert (wrong_action.kind, wrong_action.reason) == ("deny", "no-allow")
    assert (wrong_resource.kind, wrong_resource.reason) == ("deny", "no-allow")

    dispose()
    assert ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}],
    ).reason == "no-allow"


def test_every_resource_must_be_allowed():
    policy = StaticPolicy([
        _binding("session", "a", ["conversations/read"]),
        _binding("session", "b", ["conversations/read"]),
    ])
    ra.register_policy("mobile", policy)
    both = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}, {"kind": "session", "id": "b"}],
    )
    one_missing = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}, {"kind": "session", "id": "c"}],
    )
    assert both.kind == "allow"
    assert one_missing.reason == "no-allow"


def test_bindings_are_read_once_per_decision():
    policy = StaticPolicy([_binding("session", "a", ["conversations/read"])])
    ra.register_policy("mobile", policy)
    ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}, {"kind": "session", "id": "a"}],
    )
    assert policy.calls == 1


def test_condition_refusal_reason_precedes_explain():
    def expired(request):
        if request["action"] == "conversations/read":
            return ra.deny("grant-expired")
        return ra.allow()

    policy = StaticPolicy(
        [_binding("session", "a", ["conversations/read", "conversations/write"], expired)],
        explain="generic-denial",
    )
    ra.register_policy("mobile", policy)

    refused = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "a"}],
    )
    condition_allows = ra.decide(
        principal={"kind": "mobile"}, action="conversations/write",
        resources=[{"kind": "session", "id": "a"}],
    )
    no_binding = ra.decide(
        principal={"kind": "mobile"}, action="conversations/read",
        resources=[{"kind": "session", "id": "b"}],
    )
    assert (refused.kind, refused.reason) == ("deny", "grant-expired")
    assert condition_allows.kind == "allow"
    assert (no_binding.kind, no_binding.reason) == ("deny", "generic-denial")


def test_condition_receives_call_args():
    def guarded(request):
        return ra.allow() if (request.get("args") or {}).get("safe") else ra.deny("unsafe-args")

    ra.register_policy(
        "mobile",
        StaticPolicy([_binding("session", "a", ["conversations/write"], guarded)]),
    )
    assert ra.decide(
        principal={"kind": "mobile"}, action="conversations/write",
        resources=[{"kind": "session", "id": "a"}], args={"safe": True},
    ).kind == "allow"
    assert ra.decide(
        principal={"kind": "mobile"}, action="conversations/write",
        resources=[{"kind": "session", "id": "a"}], args={"safe": False},
    ).reason == "unsafe-args"


def test_policy_and_condition_failures_are_policy_failed():
    class Broken:
        def bindings(self, principal):
            raise RuntimeError("boom")

        def explain(self, request):
            return "ignored"

    ra.register_policy("broken", Broken())
    decision = ra.decide(
        principal={"kind": "broken"}, action="x/y",
        resources=[{"kind": "global"}],
    )
    assert (decision.kind, decision.reason) == ("deny", "policy-failed")

    def throws(request):
        raise ValueError("condition boom")

    ra.register_policy(
        "throws",
        StaticPolicy([_binding("session", "a", ["x/y"], throws)]),
    )
    decision = ra.decide(
        principal={"kind": "throws"}, action="x/y",
        resources=[{"kind": "session", "id": "a"}],
    )
    assert (decision.kind, decision.reason) == ("deny", "policy-failed")


def test_policy_failure_is_logged_once_between_invalidates(caplog):
    class Broken:
        def bindings(self, principal):
            raise RuntimeError("boom")

        def explain(self, request):
            return None

    ra.register_policy("broken", Broken())
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="atlas.remote_access"):
        for _ in range(3):
            ra.decide(
                principal={"kind": "broken"}, action="x/y",
                resources=[{"kind": "global"}],
            )
        assert len(caplog.records) == 1
        ra.invalidate()
        ra.decide(
            principal={"kind": "broken"}, action="x/y",
            resources=[{"kind": "global"}],
        )
        assert len(caplog.records) == 2


def test_duplicate_policy_registration_is_rejected():
    ra.register_policy("mobile", StaticPolicy([]))
    with pytest.raises(ValueError):
        ra.register_policy("mobile", StaticPolicy([]))
    with pytest.raises(ValueError):
        ra.register_policy("owner", StaticPolicy([]))


def test_allows_filters_inside_an_invocation_only():
    policy = StaticPolicy([_binding("session", "a", ["conversations/read"])])
    ra.register_policy("mobile", policy)
    with ra.invocation({"kind": "mobile"}, "conversations/read"):
        assert ra.allows({"kind": "session", "id": "a"}) is True
        assert ra.allows({"kind": "session", "id": "b"}) is False
    # Outside a Remote invocation there is no caller to filter for.
    assert ra.allows({"kind": "session", "id": "b"}) is True
    with ra.invocation({"kind": "owner"}, "conversations/read"):
        assert ra.allows({"kind": "session", "id": "b"}) is True


def test_allows_rereads_bindings_and_fails_closed():
    state = {"actions": ("conversations/read",)}

    class Dynamic:
        def bindings(self, principal):
            return (
                ra.RemoteAccessBinding(
                    ra.RemoteAccessRole("dynamic", "session", tuple(state["actions"])),
                    {"kind": "session", "id": "a"},
                ),
            )

    ra.register_policy("mobile", Dynamic())
    with ra.invocation({"kind": "mobile"}, "conversations/read"):
        assert ra.allows({"kind": "session", "id": "a"}) is True
        state["actions"] = ()
        assert ra.allows({"kind": "session", "id": "a"}) is False

    class Broken:
        def bindings(self, principal):
            raise RuntimeError("boom")

    ra.register_policy("broken", Broken())
    with ra.invocation({"kind": "broken"}, "conversations/read"):
        assert ra.allows({"kind": "session", "id": "a"}) is False


def test_snapshot_grants_are_sorted_and_exclude_events_and_denied_actions():
    def deny_secret(request):
        return ra.deny("secret-no") if request["action"] == "conversations/secret" else ra.allow()

    ra.register_policy("mobile", StaticPolicy([
        _binding(
            "session", "a",
            [
                "conversations/read", "event:message.delta",
                "conversations/write", "conversations/secret",
            ],
            deny_secret,
        ),
        _binding("global", None, ["conversations/create"]),
    ]))
    grants = ra.grants_for({"kind": "mobile"})
    by_kind = {grant["resource"]["kind"]: grant for grant in grants}
    assert by_kind["session"]["actions"] == ["conversations/read", "conversations/write"]
    assert by_kind["global"]["actions"] == ["conversations/create"]
    assert ra.snapshot_for({"kind": "mobile"}) == {
        "type": "baseline", "owner": False, "grants": grants,
    }
    assert ra.snapshot_for({"kind": "owner"}) == {"type": "baseline", "owner": True}


def test_session_token_principal_grants_and_revocation(monkeypatch):
    monkeypatch.setenv("ATLAS_API_TOKEN", "owner-token")
    assert ra.principal_for_token("owner-token") == ra.Principal("owner")

    grant = ra.create_remote_session(
        600,
        grants=[{"resource": {"kind": "session", "id": "a"},
                 "actions": ["conversations/read", "remote/tasks"]}],
    )
    assert grant["principal"] == {"kind": "remote", "id": grant["session_id"]}
    assert ra.principal_for_token(grant["token"]) == ra.Principal("remote", grant["session_id"])
    assert ra.remote_token_valid(grant["token"]) is True
    allowed = ra.decide(
        principal=ra.Principal("remote", grant["session_id"]),
        action="conversations/read",
        resources=[{"kind": "session", "id": "a"}],
    )
    other = ra.decide(
        principal=ra.Principal("remote", grant["session_id"]),
        action="conversations/read",
        resources=[{"kind": "session", "id": "b"}],
    )
    assert allowed.kind == "allow"
    assert (other.kind, other.reason) == ("deny", "no-allow")

    assert ra.revoke_remote_session(grant["session_id"]) == 1
    assert ra.principal_for_token(grant["token"]) is None
    assert ra.remote_token_valid(grant["token"]) is False
    revoked = ra.decide(
        principal=ra.Principal("remote", grant["session_id"]),
        action="conversations/read",
        resources=[{"kind": "session", "id": "a"}],
    )
    assert (revoked.kind, revoked.reason) == ("deny", "session-revoked")


def test_legacy_session_without_principal_stays_owner():
    grant = ra.create_remote_session(600)
    assert grant["principal"] == {"kind": "owner"}
    assert ra.principal_for_token(grant["token"]) == ra.Principal("owner")


@pytest.mark.asyncio
async def test_follow_pushes_upsert_remove_and_revocation():
    grant = ra.create_remote_session(
        600,
        grants=[{"resource": {"kind": "session", "id": "a"},
                 "actions": ["conversations/read"]}],
    )
    principal = ra.Principal("remote", grant["session_id"])
    cancel = asyncio.Event()
    stream = ra.follow(principal, cancel)
    baseline = await anext(stream)
    assert baseline == {
        "type": "baseline", "owner": False,
        "grants": [{"resource": {"kind": "session", "id": "a"},
                    "actions": ["conversations/read"]}],
    }

    ra.update_session_grants(grant["session_id"], [
        {"resource": {"kind": "session", "id": "a"}, "actions": ["conversations/read"]},
        {"resource": {"kind": "session", "id": "b"}, "actions": ["conversations/read"]},
    ])
    upsert = await asyncio.wait_for(anext(stream), 2)
    while upsert["type"] != "upsert":
        upsert = await asyncio.wait_for(anext(stream), 2)
    assert upsert["grant"]["resource"] == {"kind": "session", "id": "b"}

    ra.update_session_grants(grant["session_id"], [
        {"resource": {"kind": "session", "id": "a"}, "actions": ["conversations/read"]},
    ])
    removed = await asyncio.wait_for(anext(stream), 2)
    while removed["type"] != "remove":
        removed = await asyncio.wait_for(anext(stream), 2)
    assert removed["resource"] == {"kind": "session", "id": "b"}

    ra.revoke_remote_session(grant["session_id"])
    tail = []
    async for frame in stream:
        tail.append(frame)
    assert {"type": "remove", "resource": {"kind": "session", "id": "a"}} in tail
    assert tail[-1]["type"] == "deny"
    assert tail[-1]["reason"] == "revoked"
    await stream.aclose()


@pytest.mark.asyncio
async def test_follow_cancels_cleanly():
    grant = ra.create_remote_session(600, grants=[])
    principal = ra.Principal("remote", grant["session_id"])
    cancel = asyncio.Event()
    stream = ra.follow(principal, cancel)
    assert (await anext(stream))["type"] == "baseline"
    cancel.set()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(stream), 2)
    await stream.aclose()


def test_remote_page_mounts_the_snapshot_gate():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api.remote_router import router

    app = FastAPI()
    app.include_router(router)
    page = TestClient(app).get("/remote")
    assert page.status_code == 200
    for marker in (
        'id="createCard"',
        'id="replyCard"',
        "whenAccess(",
        "/ws/remote/access",
        "/api/remote/conversations/",
        "/api/remote/access/snapshot",
    ):
        assert marker in page.text
