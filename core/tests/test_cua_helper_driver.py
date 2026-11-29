"""Helper driver registration: verified-only, injectable, fail-closed route."""

from __future__ import annotations

import asyncio
import os

import pytest

from atlas.cua.broker import BrokerPeer, HelperBroker
from atlas.cua.drivers.base import CuaDriver
from atlas.cua.errors import CUA_DRIVER_UNAVAILABLE, CuaError
from atlas.cua.service import CuaService

pytestmark = pytest.mark.unit


class FakeHelperDriver(CuaDriver):
    name = "helper"

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple] = []

    def click(self, *, x: int, y: int, **_: object) -> dict:
        self.calls.append(("click", x, y))
        return {"ok": True, "action": "click", "x": x, "y": y}

    def release_input(self) -> dict:
        return {"released_keys": [], "released_buttons": []}


def _service() -> CuaService:
    return CuaService(permission_mode="full_access", driver_factories={})


async def _grant(service: CuaService, session: str = "s1") -> dict:
    return await service.request_access(
        session, reason="helper test", scope="desktop", wait_timeout=1.0,
    )


def _token(service: CuaService, grant_id: str) -> str:
    return service.mint_helper_token(
        "s1", grant_id,
        launcher_pid=os.getpid(),
        launcher_identity="test-launcher",
    )["token"]


def _peer() -> BrokerPeer:
    return BrokerPeer(
        pid=os.getpid(), launcher_pid=os.getpid(),
        launcher_identity="test-launcher", launcher_verified=True,
        in_launcher_tree=True, helper_id="atlas-cua-helper",
    )


def test_unverified_helper_driver_registration_is_refused() -> None:
    service = _service()
    with pytest.raises(CuaError) as unverified:
        service.register_helper_driver(
            FakeHelperDriver, verified=False, healthy=True,
        )
    assert unverified.value.code == CUA_DRIVER_UNAVAILABLE
    with pytest.raises(CuaError):
        service.register_helper_driver(FakeHelperDriver, verified=True, healthy=False)
    assert "helper" not in service.leases.drivers()


def test_registered_helper_driver_runs_only_after_broker_and_grant_checks() -> None:
    async def scenario() -> None:
        service = _service()
        broker = HelperBroker(b"k" * 32)
        service.attach_helper_broker(broker)
        grant = await _grant(service)
        token = _token(service, grant["grant_id"])

        # No driver registered yet: authentication passes, dispatch fails closed.
        with pytest.raises(CuaError) as unavailable:
            await service.run_helper_guarded(
                "s1", grant["grant_id"],
                lambda guard, driver: driver.click(x=1, y=2),
                token=token, peer=_peer(),
            )
        assert unavailable.value.code == CUA_DRIVER_UNAVAILABLE

        registered = service.register_helper_driver(
            FakeHelperDriver, verified=True, healthy=True,
        )
        assert registered["registered"] is True
        assert "helper" in service.leases.drivers()
        assert service.helper_id == "atlas-cua-helper"

        # Authentication succeeded above but that token is one-time; mint a
        # fresh token for the now-registered driver.
        token = _token(service, grant["grant_id"])
        result = await service.run_helper_guarded(
            "s1", grant["grant_id"],
            lambda guard, driver: driver.click(x=3, y=4),
            token=token, peer=_peer(),
        )
        assert result == {"ok": True, "action": "click", "x": 3, "y": 4}

        # The one-time token cannot be replayed.
        with pytest.raises(Exception):
            await service.run_helper_guarded(
                "s1", grant["grant_id"],
                lambda guard, driver: driver.click(x=5, y=6),
                token=token, peer=_peer(),
            )

    asyncio.run(scenario())


def test_helper_route_still_requires_a_permission_grant() -> None:
    async def scenario() -> None:
        service = _service()
        broker = HelperBroker(b"m" * 32)
        service.attach_helper_broker(broker)
        service.register_helper_driver(FakeHelperDriver, verified=True, healthy=True)
        with pytest.raises(CuaError) as required:
            await service.run_helper_guarded(
                "ungranted", None,
                lambda guard, driver: driver.click(x=0, y=0),
                token="not-a-token", peer=_peer(),
            )
        # The permission gate runs before the broker token check.
        assert required.value.code == "CUA_PERMISSION_REQUIRED"

    asyncio.run(scenario())