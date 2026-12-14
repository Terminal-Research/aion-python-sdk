"""ADKEventQueue takes events from the invocation's event loop and from other threads."""

from __future__ import annotations

import asyncio
import logging
import threading

from google.adk.events import Event

from aion.adk.server.execution.event_queue import ADKEventConsumer, ADKEventQueue


def _in_thread(fn) -> None:
    thread = threading.Thread(target=fn)
    thread.start()
    thread.join()


async def test_an_event_from_another_thread_reaches_a_waiting_consumer() -> None:
    queue = ADKEventQueue()
    event = Event(author="agent")
    waiting = asyncio.create_task(queue.dequeue_event())
    await asyncio.sleep(0)

    _in_thread(lambda: queue.enqueue_event(event))

    assert await asyncio.wait_for(waiting, 5) is event


async def test_an_error_from_another_thread_is_raised_to_the_consumer() -> None:
    queue = ADKEventQueue()
    consumer = ADKEventConsumer(queue)

    _in_thread(lambda: queue.enqueue_error(ValueError("boom")))
    await asyncio.sleep(0)
    queue.close()

    try:
        [event async for event in consumer.consume_all()]
    except ValueError as exc:
        assert str(exc) == "boom"
    else:
        raise AssertionError("the error was not raised")


async def test_events_from_the_loop_and_another_thread_keep_their_order(caplog) -> None:
    queue = ADKEventQueue()
    consumer = ADKEventConsumer(queue)
    first, second, third = (Event(author="agent") for _ in range(3))

    queue.enqueue_event(first)
    _in_thread(lambda: queue.enqueue_event(second))
    await asyncio.sleep(0)
    queue.enqueue_event(third)
    queue.close()

    assert [event async for event in consumer.consume_all()] == [first, second, third]


async def test_an_event_from_another_thread_after_the_close_is_dropped(caplog) -> None:
    queue = ADKEventQueue()
    consumer = ADKEventConsumer(queue)

    with caplog.at_level(logging.WARNING):
        _in_thread(lambda: queue.enqueue_event(Event(author="agent")))
        queue.close()
        await asyncio.sleep(0)

    assert [event async for event in consumer.consume_all()] == []
    assert "queue is closed" in caplog.text
