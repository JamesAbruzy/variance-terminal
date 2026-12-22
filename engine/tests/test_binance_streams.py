"""StreamSet: Binance subscriptions as a desired state, sent in batches with a minimum gap.

Binance disconnects a spot socket that receives more than 5 messages a second (pings and
pongs included), so control messages are batched and spaced; after a reconnect everything
wanted is sent again. No network: the "socket" is a list.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from typing import Any

import pytest

from app.venues.binance.constants import CONTROL_MIN_GAP_S, SUBSCRIBE_CHUNK
from app.venues.binance.streams import StreamSet
from app.venues.errors import VenueUnavailable


class Socket:
    def __init__(self) -> None:
        self.sent: list[tuple[float, dict[str, Any]]] = []
        self.fail = False

    async def send(self, obj: Any) -> None:
        if self.fail:
            raise VenueUnavailable("not connected")
        self.sent.append((time.monotonic(), obj))

    def messages(self) -> list[tuple[str, list[str]]]:
        return [(m["method"], m["params"]) for _, m in self.sent]


async def handler(data: Any, received_at: Any) -> None:
    return None


def test_defaults_keep_under_binance_message_limits() -> None:
    # 1 / 0.3 s = 3.3 control messages a second, plus one ping every 2.5 s: below 5.
    assert CONTROL_MIN_GAP_S >= 0.25
    assert SUBSCRIBE_CHUNK <= 200  # Binance allows 1024 streams per connection


async def test_only_the_difference_is_sent_and_nothing_twice() -> None:
    socket = Socket()
    streams = StreamSet("spot", min_gap_s=0.0)
    streams.attach(socket.send)
    streams.add("a@aggTrade", handler)
    streams.add("b@aggTrade", handler)
    await streams.sync()
    await streams.sync()  # nothing new
    streams.remove("a@aggTrade")
    streams.add("c@aggTrade", handler)
    await streams.sync()
    assert socket.messages() == [
        ("SUBSCRIBE", ["a@aggTrade", "b@aggTrade"]),
        ("UNSUBSCRIBE", ["a@aggTrade"]),
        ("SUBSCRIBE", ["c@aggTrade"]),
    ]
    assert [m["id"] for _, m in socket.sent] == [1, 2, 3]
    assert streams.wanted == ("b@aggTrade", "c@aggTrade")
    assert streams.handler("b@aggTrade") is handler and streams.handler("a@aggTrade") is None


async def test_big_batches_are_chunked_and_spaced() -> None:
    socket = Socket()
    streams = StreamSet("futures-public", min_gap_s=0.05, chunk=2)
    streams.attach(socket.send)
    for i in range(5):
        streams.add(f"s{i}@depth@100ms", handler)
    await streams.sync()
    assert [len(params) for _, params in socket.messages()] == [2, 2, 1]
    times = [at for at, _ in socket.sent]
    assert all(later - earlier >= 0.045 for earlier, later in itertools.pairwise(times))


async def test_resend_all_after_a_reconnect() -> None:
    socket = Socket()
    streams = StreamSet("spot", min_gap_s=0.0)
    streams.attach(socket.send)
    streams.add("a@aggTrade", handler)
    await streams.sync()
    new_socket = Socket()
    streams.attach(new_socket.send)
    await streams.resend_all()
    assert new_socket.messages() == [("SUBSCRIBE", ["a@aggTrade"])]


async def test_a_failed_send_leaves_the_stream_pending() -> None:
    socket = Socket()
    streams = StreamSet("spot", min_gap_s=0.0)
    streams.attach(socket.send)
    streams.add("a@aggTrade", handler)
    socket.fail = True
    with pytest.raises(VenueUnavailable):
        await streams.sync()
    socket.fail = False
    await streams.sync()
    assert socket.messages() == [("SUBSCRIBE", ["a@aggTrade"])]


async def test_the_background_task_coalesces_a_burst() -> None:
    socket = Socket()
    streams = StreamSet("spot", min_gap_s=0.0, coalesce_s=0.02)
    streams.attach(socket.send)
    streams.start()
    try:
        for name in ("a", "b", "c"):
            streams.add(f"{name}@aggTrade", handler)
        for _ in range(100):
            if socket.sent:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert socket.messages() == [("SUBSCRIBE", ["a@aggTrade", "b@aggTrade", "c@aggTrade"])]
    finally:
        await streams.stop()


async def test_refusals_are_described_by_what_was_asked() -> None:
    socket = Socket()
    streams = StreamSet("spot", min_gap_s=0.0)
    streams.attach(socket.send)
    for i in range(7):
        streams.add(f"s{i}@aggTrade", handler)
    await streams.sync()
    assert streams.describe(1) == (
        "SUBSCRIBE s0@aggTrade, s1@aggTrade, s2@aggTrade, s3@aggTrade, s4@aggTrade ..."
    )
    assert streams.describe(99) == "request 99"
    streams.add("x@aggTrade", handler)
    await streams.sync()
    streams.on_ack(2)
    assert streams.describe(2) == "request 2"  # acknowledged: forgotten
