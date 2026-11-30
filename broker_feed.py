"""
The internal server's live data source: OpenSky responses pushed in by
the DMZ server instead of fetched from the internet.

The DMZ owns all contact with OpenSky. Each response it fetches is
forwarded to POST /internal/ingest, which puts it in a BrokerFeed. The
polling thread reads it through a BrokerFeedClient, a drop-in for
OpenSkyClient, so the rest of the pipeline (OpenSkyAdapter -> commands
-> TrackerWorker -> tracker) is the same for live data and for replays.
"""

import logging
import queue

import config

logger = logging.getLogger(__name__)


class NoNewStatesError(Exception):
    """No response arrived while waiting; the poll is skipped quietly."""


class BrokerFeedFullError(RuntimeError):
    """The polling thread has fallen behind; the response is refused."""


class BrokerFeed:
    """
    Thread-safe mailbox between the ingest endpoint (request threads)
    and the polling thread. Holds raw (response_time, states) pairs.
    """

    def __init__(self, max_pending=config.BROKER_FEED_MAX_PENDING):
        self._pending = queue.Queue(maxsize=max_pending)

    @property
    def pending(self):
        return self._pending.qsize()

    def push(self, response_time, states):
        try:
            self._pending.put_nowait((response_time, states))
        except queue.Full:
            raise BrokerFeedFullError(
                "The tracker is still applying earlier updates"
            ) from None

    def pop(self, timeout):
        """The oldest response, or raise NoNewStatesError after `timeout` s."""
        try:
            return self._pending.get(timeout=timeout)
        except queue.Empty:
            raise NoNewStatesError() from None

    def clear(self):
        """Drop responses nobody has read (e.g. from before a replay)."""
        dropped = 0

        while True:
            try:
                self._pending.get_nowait()
            except queue.Empty:
                break
            dropped += 1

        if dropped:
            logger.info("Dropped %d stale forwarded responses", dropped)


class BrokerFeedClient:
    """
    Same interface as OpenSkyClient (get_states, seconds_until_next_poll,
    authenticated, close), reading from a BrokerFeed.

    get_states() waits briefly for the next response and raises
    NoNewStatesError when none came, so the polling loop can check its
    stop event between waits. The DMZ decides how often to poll OpenSky.
    """

    def __init__(self, feed, wait_seconds=config.BROKER_FEED_WAIT_SECONDS):
        self._feed = feed
        self._wait_seconds = wait_seconds
        # Responses queued before this source started (e.g. while a
        # replay was running) are out of date.
        feed.clear()

    # The credentials live in the DMZ; this side never sees them.
    authenticated = False

    def get_states(self, bounding_box=None):
        return self._feed.pop(self._wait_seconds)

    def seconds_until_next_poll(self):
        # get_states() does the waiting.
        return 0

    def close(self):
        pass
