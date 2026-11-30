"""
The DMZ's connection to the internal tracker server.

InternalClient is a remote proxy: the DMZ calls it as if the tracker
were local, and it turns each call into an authenticated HTTP request
to internal_server.py. It is the only DMZ code that knows the internal
address and the service token.
"""

import logging

import httpx

import config

logger = logging.getLogger(__name__)

TOKEN_HEADER = "X-Internal-Token"


class InternalServiceUnavailableError(RuntimeError):
    """The internal server could not be reached or did not answer in time."""


class InternalClient:
    """
    http: an httpx.Client to send requests with (tests pass FastAPI's
    TestClient wrapping the internal app, which is an httpx.Client).
    Without one, a client for `base_url` is created.
    """

    def __init__(
        self,
        base_url=config.INTERNAL_URL,
        token=config.INTERNAL_TOKEN,
        timeout=config.INTERNAL_REQUEST_TIMEOUT_SECONDS,
        http=None,
    ):
        if not token:
            raise ValueError(
                "An internal service token is required "
                "(set JACOBSKY_INTERNAL_TOKEN, or use run_servers.py)"
            )

        self._token = token
        self._http = (
            http if http is not None
            else httpx.Client(base_url=base_url, timeout=timeout)
        )

    def close(self):
        self._http.close()

    def request(self, method, path, params=None, json=None):
        """
        Send one request with the service token and return the
        httpx.Response, whatever its status. Raises
        InternalServiceUnavailableError when there is no response.
        """
        try:
            return self._http.request(
                method,
                path,
                params=params,
                json=json,
                headers={TOKEN_HEADER: self._token},
            )
        except httpx.TransportError as error:
            raise InternalServiceUnavailableError(
                f"Internal server unreachable: {error}"
            ) from error

    def source_mode(self):
        """'live' or 'replay'. Raises on any error response."""
        reply = self.request("GET", "/source")
        reply.raise_for_status()
        return reply.json()["mode"]

    def ingest(self, response_time, states):
        """Forward one OpenSky response; returns the httpx.Response."""
        return self.request(
            "POST",
            "/internal/ingest",
            json={"time": response_time, "states": states},
        )
