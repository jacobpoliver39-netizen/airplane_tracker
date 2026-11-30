import threading

import pytest

import main
from aircraft_tracker import AircraftTracker
from broker_feed import (
    BrokerFeed,
    BrokerFeedClient,
    BrokerFeedFullError,
    NoNewStatesError,
)
from command_queue import ImmediateCommandExecutor
from logging_service import LoggingService
from opensky_client import OpenSkyClient


@pytest.fixture(autouse=True)
def isolated_logging(tmp_path):
    LoggingService.reset()
    LoggingService.initialize(log_dir=tmp_path)
    yield
    LoggingService.reset()


def make_state(callsign, time_position):
    """An OpenSky state array (17 fields) for an airborne aircraft."""
    return [
        "abc123", callsign, "Greece", time_position, time_position,
        23.1, 40.7, 3000.0, False, 200.0, 90.0,
        0.0, None, 3000.0, "1234", False, 0,
    ]


def test_feed_returns_responses_in_order():
    feed = BrokerFeed()
    feed.push(1, ["a"])
    feed.push(2, ["b"])

    assert feed.pending == 2
    assert feed.pop(timeout=0) == (1, ["a"])
    assert feed.pop(timeout=0) == (2, ["b"])


def test_empty_feed_raises_after_waiting():
    with pytest.raises(NoNewStatesError):
        BrokerFeed().pop(timeout=0.01)


def test_full_feed_refuses_more():
    feed = BrokerFeed(max_pending=2)
    feed.push(1, [])
    feed.push(2, [])

    with pytest.raises(BrokerFeedFullError):
        feed.push(3, [])

    assert feed.pending == 2


def test_new_client_drops_stale_responses():
    feed = BrokerFeed()
    feed.push(1, [])

    BrokerFeedClient(feed)

    assert feed.pending == 0


def test_client_has_the_opensky_client_interface():
    client = BrokerFeedClient(BrokerFeed(), wait_seconds=0)

    for name in ("get_states", "seconds_until_next_poll", "close"):
        assert callable(getattr(client, name))
        assert callable(getattr(OpenSkyClient, name))

    assert client.authenticated is False
    assert client.seconds_until_next_poll() == 0


def test_client_waits_for_a_pushed_response():
    feed = BrokerFeed()
    client = BrokerFeedClient(feed, wait_seconds=2)
    threading.Timer(0.05, feed.push, args=(7, [])).start()

    assert client.get_states() == (7, [])


def test_polling_loop_applies_forwarded_states_and_skips_quiet_waits():
    """The unchanged polling loop works with the feed as its client."""
    feed = BrokerFeed()
    client = BrokerFeedClient(feed, wait_seconds=0.01)
    tracker = AircraftTracker()
    stop = threading.Event()

    feed.push(1000, [make_state(callsign="FWD1", time_position=1000)])
    thread = threading.Thread(
        target=main.main,
        kwargs={
            "stop_event": stop,
            "client": client,
            "tracker": tracker,
            "executor": ImmediateCommandExecutor(tracker),
        },
    )
    thread.start()

    try:
        for _ in range(200):
            if "FWD1" in tracker.get_sorted_aircrafts():
                break
            stop.wait(0.01)
        # Several empty waits pass without ending the loop.
        stop.wait(0.05)
        assert thread.is_alive()
    finally:
        stop.set()
        thread.join(5)

    assert "FWD1" in tracker.get_sorted_aircrafts()
