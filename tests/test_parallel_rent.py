"""Parallel rent() calls on one client must not cross or overwrite each other.

The daemon shares one client across every worker on an API key, so parallel
rents are the normal case. `_pending_rents` used to be a FIFO queue whose
`rent_pending` popped the head without looking at schedule_id, so two rents
whose rent_pending frames arrived out of order got each other's event ids, and
two rents for the same schedule (idempotent resume) were answered by matching
that ignored schedule.
"""
from __future__ import annotations

import asyncio

import pytest

from ceki_sdk import ConnectOptions, connect
from ceki_sdk._exceptions import CekiError, ProviderOffline

from .conftest import MockRelayServer


@pytest.fixture(autouse=True)
def _force_ws(monkeypatch):
    monkeypatch.setenv("CEKI_FORCE_WS", "1")


@pytest.mark.asyncio
async def test_two_schedules_out_of_order_rent_pending_keep_their_sessions(
    mock_relay: MockRelayServer,
) -> None:
    url = f"ws://127.0.0.1:{mock_relay.port}"
    client = await connect("testkey", ConnectOptions(relay_url=url))

    t_a = asyncio.create_task(client.rent(101))
    t_b = asyncio.create_task(client.rent(202))
    await mock_relay.wait_for_message("rent", browser_id=101)
    await mock_relay.wait_for_message("rent", browser_id=202)

    # rent_pending for 202 arrives first: schedule_id says whose event it is.
    await mock_relay.send_to_all({"type": "rent_pending", "event_id": "evt-B", "schedule_id": 202})
    await mock_relay.send_to_all({"type": "rent_pending", "event_id": "evt-A", "schedule_id": 101})
    await asyncio.sleep(0.05)

    await mock_relay.send_to_all({
        "type": "match", "event_id": "evt-A", "schedule_id": 101,
        "session_id": "sess-A", "chat_topic_id": None, "browser_info": {},
    })
    await mock_relay.send_to_all({
        "type": "match", "event_id": "evt-B", "schedule_id": 202,
        "session_id": "sess-B", "chat_topic_id": None, "browser_info": {},
    })

    a, b = await asyncio.wait_for(asyncio.gather(t_a, t_b), timeout=5)
    assert (a.session_id, a.schedule_id) == ("sess-A", 101)
    assert (b.session_id, b.schedule_id) == ("sess-B", 202)
    await client.close()


@pytest.mark.asyncio
async def test_two_concurrent_rents_of_the_same_schedule_both_resolve(
    mock_relay: MockRelayServer,
) -> None:
    url = f"ws://127.0.0.1:{mock_relay.port}"
    client = await connect("testkey", ConnectOptions(relay_url=url))

    t_a = asyncio.create_task(client.rent(42))
    t_b = asyncio.create_task(client.rent(42))
    await mock_relay.wait_for_message("rent", browser_id=42)
    await asyncio.sleep(0.05)

    await mock_relay.send_to_all({"type": "rent_pending", "event_id": "e1", "schedule_id": 42})
    await mock_relay.send_to_all({"type": "rent_pending", "event_id": "e2", "schedule_id": 42})
    await asyncio.sleep(0.05)
    await mock_relay.send_to_all({
        "type": "match", "event_id": "e1", "schedule_id": 42,
        "session_id": "sess-same", "chat_topic_id": None, "browser_info": {},
    })
    await mock_relay.send_to_all({
        "type": "match", "event_id": "e2", "schedule_id": 42,
        "session_id": "sess-same", "chat_topic_id": None, "browser_info": {},
    })

    a, b = await asyncio.wait_for(asyncio.gather(t_a, t_b), timeout=5)
    assert a.session_id == b.session_id == "sess-same"
    await client.close()


@pytest.mark.asyncio
async def test_rent_error_reaches_the_matching_caller(mock_relay: MockRelayServer) -> None:
    url = f"ws://127.0.0.1:{mock_relay.port}"
    client = await connect("testkey", ConnectOptions(relay_url=url))

    t_a = asyncio.create_task(client.rent(101))
    t_b = asyncio.create_task(client.rent(202))
    await mock_relay.wait_for_message("rent", browser_id=101)
    await mock_relay.wait_for_message("rent", browser_id=202)
    await mock_relay.send_to_all({"type": "rent_pending", "event_id": "evt-A", "schedule_id": 101})
    await mock_relay.send_to_all({"type": "rent_pending", "event_id": "evt-B", "schedule_id": 202})
    await asyncio.sleep(0.05)

    await mock_relay.send_to_all({
        "type": "rent.error", "event_id": "evt-B", "schedule_id": 202,
        "code": "provider_offline", "message": "busy",
    })

    with pytest.raises(ProviderOffline):
        await asyncio.wait_for(t_b, timeout=5)

    await mock_relay.send_to_all({
        "type": "match", "event_id": "evt-A", "schedule_id": 101,
        "session_id": "sess-A", "chat_topic_id": None, "browser_info": {},
    })
    a = await asyncio.wait_for(t_a, timeout=5)
    assert a.session_id == "sess-A"
    await client.close()


@pytest.mark.asyncio
async def test_disconnect_rejects_an_in_flight_rent() -> None:
    from ceki_sdk._client import Client

    sent: list[dict] = []

    async def fake_ws_send(msg):
        sent.append(msg)

    client = Client(
        api_key="k", relay_url="ws://127.0.0.1:1", api_url="https://a",
        chat_url="https://c", reconnect=False,
    )
    client._ws_send = fake_ws_send  # type: ignore[method-assign]
    task = asyncio.create_task(client.rent(42))
    await asyncio.sleep(0.05)
    assert sent == [{"type": "rent", "browser_id": 42}]

    await client.disconnect()
    with pytest.raises(CekiError):
        await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_cdp_dc_error_without_ok_rejects() -> None:
    from ceki_sdk._browser import Browser
    from ceki_sdk._client import Client
    from ceki_sdk._models import Match

    client = Client(
        api_key="k", relay_url="wss://r", api_url="https://a", chat_url="https://c",
        reconnect=False,
    )
    browser = Browser(client=client, match=Match.model_validate({
        "session_id": "s1", "schedule_id": 1, "event_id": "e1", "chat_topic_id": None,
        "provider_user_id": None, "browser_info": {},
    }))
    loop = asyncio.get_event_loop()
    fut = loop.create_future()
    fut._cdp_transport = "dc"
    browser._pending_cdp[7] = fut
    # Extension P2P reply: type with a dash, error, no `ok`.
    await browser._on_cdp_response({
        "type": "cdp-response", "id": 7, "error": {"code": -32601, "message": "blocked"},
    })
    with pytest.raises(Exception, match="blocked"):
        await fut
