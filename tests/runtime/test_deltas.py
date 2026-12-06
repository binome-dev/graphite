"""Deltas reach a caller streaming the run, from any task or thread of a step,
and only that caller; they are never published or stored."""

import asyncio
import threading
from typing import List

import pytest

from grafi.runtime import Delta
from grafi.runtime import deltas_to
from grafi.runtime import emit_delta
from grafi.runtime import streaming
from grafi.runtime.deltas import deltas_for


def test_without_a_receiver_emitting_does_nothing() -> None:
    assert not streaming()
    emit_delta("lost")  # No error, and no one gets it.


def test_a_binding_holds_for_its_block_and_none_unbinds() -> None:
    received: List[Delta] = []
    with deltas_to(received.append, "outer"):
        assert streaming()
        emit_delta("a")
        emit_delta("")  # Nothing to stream.
        with deltas_to(None):
            assert not streaming()
            emit_delta("dropped")
        with deltas_for("call"):  # As the function answering a call emits.
            emit_delta("b")
        emit_delta("c")
    assert not streaming()
    assert received == [
        Delta("a", "outer"),
        Delta("b", "outer", tool_call_id="call"),
        Delta("c", "outer"),
    ]


@pytest.mark.asyncio
async def test_deltas_from_a_worker_thread_arrive_on_the_loop() -> None:
    loop_thread = threading.get_ident()
    arrived_in: List[int] = []
    received: List[Delta] = []

    def receive(delta: Delta) -> None:
        arrived_in.append(threading.get_ident())
        received.append(delta)

    with deltas_to(receive):
        await asyncio.to_thread(emit_delta, "from a thread")
    await asyncio.sleep(0)  # Its callback runs on the loop.
    assert received == [Delta("from a thread")]
    assert arrived_in == [loop_thread]
