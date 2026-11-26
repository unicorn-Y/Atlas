"""HPACK-43: dashboard-mediated OAuth callback registry."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from atlas.mcp.oauth import DashboardFlowError, DashboardOAuthFlow, OAuthError

AUTH_URL = "https://auth.example/authorize?client_id=atlas&state=s1"


def _clock(value: list[float]) -> Any:
    return lambda: value[0]


@pytest.mark.unit
def test_start_pending_and_complete_once() -> None:
    now = [1000.0]
    fake_clock = _clock(now)
    flow = DashboardOAuthFlow(clock=fake_clock)
    started = flow.start(
        server_name="filesystem",
        authorization_url=AUTH_URL,
        state="s1",
        ttl=300.0,
        now=fake_clock,
    )
    assert set(started) == {"flow_id", "authorization_url", "expires_at"}
    assert started["expires_at"] == 1300.0
    pending = flow.pending("filesystem")
    assert pending is not None
    assert pending["flow_id"] == started["flow_id"]
    assert pending["authorization_url"] == AUTH_URL
    assert flow.pending("other-server") is None

    completed = flow.complete(started["flow_id"], code="auth-code", state="s1")
    assert completed["code"] == "auth-code"
    assert completed["server_name"] == "filesystem"
    assert flow.pending("filesystem") is None
    with pytest.raises(DashboardFlowError):
        flow.complete(started["flow_id"], code="auth-code", state="s1")


@pytest.mark.unit
def test_state_mismatch_does_not_consume_the_flow() -> None:
    flow = DashboardOAuthFlow()
    started = flow.start(server_name="srv", authorization_url=AUTH_URL, state="right")
    with pytest.raises(DashboardFlowError):
        flow.complete(started["flow_id"], code="auth-code", state="wrong")
    assert flow.pending("srv") is not None
    completed = flow.complete(started["flow_id"], code="auth-code", state="right")
    assert completed["code"] == "auth-code"


@pytest.mark.unit
def test_expiry_and_cancel() -> None:
    now = [0.0]
    fake_clock = _clock(now)
    flow = DashboardOAuthFlow(clock=fake_clock)
    started = flow.start(
        server_name="srv", authorization_url=AUTH_URL, state="s1", ttl=10.0, now=fake_clock
    )
    now[0] = 10.0
    assert flow.pending("srv") is None
    assert flow.expire() == []

    second = flow.start(
        server_name="srv", authorization_url=AUTH_URL, state="s2", ttl=10.0, now=fake_clock
    )
    now[0] = 25.0
    assert flow.expire() == [second["flow_id"]]
    with pytest.raises(DashboardFlowError):
        flow.complete(second["flow_id"], code="auth-code", state="s2")

    third = flow.start(
        server_name="srv", authorization_url=AUTH_URL, state="s3", ttl=10.0, now=fake_clock
    )
    assert flow.cancel(third["flow_id"], reason="user closed the browser") is True
    assert flow.cancel(third["flow_id"]) is False
    assert flow.pending("srv") is None
    assert started["flow_id"] != third["flow_id"]


@pytest.mark.unit
def test_concurrent_complete_only_one_wins() -> None:
    flow = DashboardOAuthFlow()
    started = flow.start(server_name="srv", authorization_url=AUTH_URL, state="s1")
    barrier = threading.Barrier(2)

    def worker() -> str:
        barrier.wait(timeout=5)
        try:
            flow.complete(started["flow_id"], code="auth-code", state="s1")
        except DashboardFlowError:
            return "rejected"
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(worker), pool.submit(worker))
        results = [future.result(timeout=10) for future in futures]
    assert sorted(results) == ["accepted", "rejected"]


@pytest.mark.unit
def test_start_validates_inputs() -> None:
    flow = DashboardOAuthFlow()
    with pytest.raises(DashboardFlowError):
        flow.start(
            server_name="../evil", authorization_url=AUTH_URL, state="s1"
        )
    with pytest.raises(OAuthError):
        flow.start(
            server_name="srv", authorization_url="http://evil.example/authorize", state="s1"
        )
    with pytest.raises(DashboardFlowError):
        flow.start(server_name="srv", authorization_url=AUTH_URL, state="")
    with pytest.raises(DashboardFlowError):
        flow.start(
            server_name="srv", authorization_url=AUTH_URL, state="s1", ttl=0
        )
