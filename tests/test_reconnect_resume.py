"""A reconnect must reclaim the sessions the client still holds.

The bug this guards: after a drop the SDK reconnected the socket and stopped
there. On the relay a fresh socket is a NEW connection — the old one was reaped
from the renter registry on close — so the session stayed ACTIVE with nobody
able to receive its ``cdp_response``: commands kept going out, answers went
nowhere, every call timed out although the provider was healthy (`ceki wait`,
`ceki vault apply --session` and any one-shot fallback triggered it).
"""
from __future__ import annotations

import asyncio

import pytest

from ceki_sdk import ConnectOptions, connect

from .conftest import MockRelayServer


@pytest.fixture(autouse=True)
def _force_ws_transport(monkeypatch):
    """Reconnect is a WS-level concern; keep WebRTC out of the picture."""
    monkeypatch.setenv("CEKI_FORCE_WS", "1")


async def _rent_one(browser_id: int, client, mock_relay: MockRelayServer):
    """Rent a session over the mock relay and return the Browser."""
    rent_task = asyncio.create_task(client.rent(schedule_id=browser_id))
    await mock_relay.wait_for_message("rent")
    await mock_relay.send_to_all(
        {"type": "rent_pending", "event_id": str(browser_id), "schedule_id": browser_id}
    )
    await asyncio.sleep(0.05)
    await mock_relay.send_to_all({
        "type": "match",
        "event_id": str(browser_id),
        "session_id": str(browser_id),
        "schedule_id": browser_id,
        "capabilities": {},
        "price_per_min": 0.01,
    })
    return await asyncio.wait_for(rent_task, timeout=10)


@pytest.mark.asyncio
async def test_reconnect_resumes_every_held_session(mock_relay: MockRelayServer) -> None:
    url = f"ws://127.0.0.1:{mock_relay.port}"
    client = await connect("testkey", ConnectOptions(relay_url=url, reconnect=True))

    browser = await _rent_one(240, client, mock_relay)
    assert browser.session_id == "240"
    assert "240" in client._active_browsers

    # Drop from the server side: the client must reconnect AND resume.
    for ws in list(mock_relay.connections):
        await ws.close()

    # The reconnect loop backs off ~1s before its first attempt.
    resume_msg = await mock_relay.wait_for_message("resume", timeout=20.0)
    assert resume_msg["session_id"] == "240"

    # The relay answers resume_ok — the client must treat the address as restored.
    await mock_relay.send_to_all({"type": "resume_ok", "session_id": "240"})
    await asyncio.sleep(0.3)

    await client.close()


@pytest.mark.asyncio
async def test_reconnect_resume_failure_does_not_kill_the_connection(
    mock_relay: MockRelayServer,
) -> None:
    """A session that cannot be reclaimed is gone anyway — the client keeps its
    socket instead of tearing everything down over one dead session."""
    url = f"ws://127.0.0.1:{mock_relay.port}"
    client = await connect("testkey", ConnectOptions(relay_url=url, reconnect=True))

    await _rent_one(241, client, mock_relay)

    for ws in list(mock_relay.connections):
        await ws.close()

    resume_msg = await mock_relay.wait_for_message("resume", timeout=20.0)
    assert resume_msg["session_id"] == "241"

    await mock_relay.send_to_all({
        "type": "resume_failed",
        "session_id": "241",
        "reason": "not_found",
    })
    await asyncio.sleep(0.5)

    # Still connected after the failed reclaim.
    assert client._ws is not None
    assert not client._closed
    await client.close()
