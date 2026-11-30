"""
The DMZ's OpenSky poller.

OpenSkyRelay is the only code in the system that calls OpenSky. It runs
in the DMZ server, fetches /states/all on OpenSky's schedule (backing
off on 429), and forwards each validated response to the internal
server's ingest endpoint. While the internal server is replaying a
recording it fetches nothing, so no OpenSky credits are spent.
"""

import logging
import threading
import time

import httpx
import requests

import config
from internal_client import InternalServiceUnavailableError
from opensky_client import OpenSkyRateLimitError

logger = logging.getLogger(__name__)


class OpenSkyRelay:

    def __init__(
        self,
        opensky,
        internal,
        idle_check_seconds=config.DMZ_IDLE_CHECK_SECONDS,
        clock=time.time,
    ):
        self._opensky = opensky
        self._internal = internal
        self._idle_check_seconds = idle_check_seconds
        self._clock = clock

        self._thread = None
        self._stop_event = threading.Event()

        # Monitoring, shown under "relay" in the DMZ's GET /stats.
        self.forwarded_count = 0
        self.failed_count = 0
        self.last_forwarded_at = None

    # --- lifecycle -------------------------------------------------------

    def start(self):
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="opensky-relay", daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout=config.REQUEST_TIMEOUT_SECONDS + 5):
        self._stop_event.set()

        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

        self._opensky.close()

    @property
    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    def status(self):
        return {
            "running": self.is_running,
            "forwarded": self.forwarded_count,
            "failed": self.failed_count,
            "last_forwarded_at": self.last_forwarded_at,
        }

    # --- polling ---------------------------------------------------------

    def _run(self):
        logger.info(
            "Relaying OpenSky to the internal server every %d s (%s access)",
            config.POLL_INTERVAL_SECONDS,
            "authenticated" if self._opensky.authenticated else "anonymous",
        )

        while not self._stop_event.is_set():
            try:
                wait_seconds = self.run_once()
            except Exception:
                # Never let an unexpected error end the relay thread.
                logger.exception("Unexpected error in the OpenSky relay")
                wait_seconds = config.POLL_INTERVAL_SECONDS

            self._stop_event.wait(wait_seconds)

    def run_once(self):
        """
        One cycle: check the internal source, fetch from OpenSky if it is
        live, forward the response. Returns the seconds to wait before
        the next cycle.
        """
        try:
            mode = self._internal.source_mode()
        except InternalServiceUnavailableError as error:
            logger.warning("%s", error)
            return self._idle_check_seconds
        except httpx.HTTPStatusError as error:
            # 401 here means the two servers were given different tokens.
            logger.error("Internal server refused the source check: %s", error)
            return config.POLL_INTERVAL_SECONDS

        if mode != "live":
            return self._idle_check_seconds

        try:
            response_time, states = self._opensky.get_states()
        except OpenSkyRateLimitError as error:
            logger.warning("%s", error)
            return max(
                self._opensky.seconds_until_next_poll(),
                error.retry_after_seconds or 0,
            )
        except (requests.RequestException, ValueError) as error:
            logger.warning("OpenSky request failed or returned invalid data: %s", error)
            return self._opensky.seconds_until_next_poll()

        self._forward(response_time, states)
        return self._opensky.seconds_until_next_poll()

    def _forward(self, response_time, states):
        try:
            reply = self._internal.ingest(response_time, states)
        except InternalServiceUnavailableError as error:
            self.failed_count += 1
            logger.warning("Could not forward OpenSky response: %s", error)
            return

        if reply.status_code == 409:
            # A replay started between the mode check and the forward.
            logger.info("Internal server switched to replay; response dropped")
        elif reply.status_code >= 400:
            self.failed_count += 1
            logger.warning(
                "Internal server refused the OpenSky response (%d): %s",
                reply.status_code,
                reply.text[:200],
            )
        else:
            self.forwarded_count += 1
            self.last_forwarded_at = self._clock()
