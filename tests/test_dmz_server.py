"""
Tests for the DMZ tier: dmz_server.py, internal_client.py and
opensky_relay.py.

Most tests wire the DMZ to a real internal app in the same process: the
DMZ's InternalClient sends its requests through FastAPI's TestClient
(an httpx.Client), so every call crosses the real HTTP interface,
headers and token check included, without opening a port.
"""

import subprocess
import sys
import typing
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import config
import dmz_server
import internal_server
import main
from aircraft_tracker import AircraftTracker
from internal_client import (
    InternalClient,
)
from logging_service import LoggingService
from opensky_client import OpenSkyRateLimitError
from opensky_relay import OpenSkyRelay
from polling_service import SourceBusyError
from ranking_strategies import RANKING_STRATEGIES
from tracker_observers import attach_default_observers

TOKEN = "test-internal-token"
API_KEY = "test-api-key"
REPO_ROOT = Path(__file__).resolve().parent.parent


class FakePolling:
    """The parts of PollingService the internal endpoints use."""

    def __init__(self, error=None):
        self.is_replaying = False
        self.error = error
        self.calls = []

    def status(self):
        mode = "replay" if self.is_replaying else "live"
        return {"mode": mode, "recording": None, "speed": 1.0,
                "loop": False, "progress": None,
                "clock": {"now": 1.0, "speed": 1.0}}

    def list_recordings(self):
        return [{"name": "session.jsonl", "kind": "recording"}]

    def worker_status(self):
        return {"running": True, "queue_depth": 0, "processed": 0, "failed": 0}

    def _record(self, *call):
        self.calls.append(call)
        if self.error is not None:
            raise self.error
        return self.status()

    def start_replay(self, name, speed=1.0, loop=False):
        return self._record("replay", name, speed, loop)

    def set_speed(self, speed):
        return self._record("speed", speed)

    def go_live(self):
        return self._record("live")


def make_internal_app(polling=None, tracker=None):
    tracker = tracker if tracker is not None else AircraftTracker()
    return internal_server.create_app(internal_server.AppServices(
        tracker=tracker,
        polling=polling if polling is not None else FakePolling(),
        observers=attach_default_observers(tracker, geofences=[]),
    ), token=TOKEN)


def internal_client_for(internal_app, token=TOKEN):
    return InternalClient(
        token=token, http=TestClient(internal_app, base_url="http://internal")
    )


def make_dmz(internal_app=None, api_key=API_KEY, token=TOKEN, relay=None):
    internal_app = internal_app if internal_app is not None else make_internal_app()
    internal = internal_client_for(internal_app, token=token)
    return TestClient(
        dmz_server.create_app(internal=internal, api_key=api_key, relay=relay)
    )


class UnreachableHttp:
    """An httpx.Client stand-in whose server is down."""

    def request(self, *args, **kwargs):
        raise httpx.ConnectError("connection refused")

    def close(self):
        pass


def make_state(callsign, time_position, longitude=23.1):
    return [
        "abc123", callsign, "Greece", time_position, time_position,
        longitude, 40.7, 3000.0, False, 200.0, 90.0,
        0.0, None, 3000.0, "1234", False, 0,
    ]


# --- the DMZ holds none of the tracker -----------------------------------------

def test_dmz_does_not_load_the_tracker_or_its_logic():
    """
    Run in a fresh interpreter: in this one the tests have already
    imported everything.
    """
    forbidden = [
        "aircraft", "aircraft_tracker", "commands", "command_queue",
        "trajectory_predictor", "prediction_strategies", "tracker_observers",
        "polling_service", "internal_server", "opensky_adapter",
    ]
    code = (
        "import sys, dmz_server\n"
        f"loaded = [m for m in {forbidden!r} if m in sys.modules]\n"
        "print(','.join(loaded))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    )

    assert result.stdout.strip() == ""


def test_rank_options_match_the_internal_ranking_strategies():
    assert set(typing.get_args(dmz_server.RankOption)) == set(RANKING_STRATEGIES)


def test_internal_client_requires_a_token():
    with pytest.raises(ValueError, match="token"):
        InternalClient(token=None, http=UnreachableHttp())


# --- forwarding ---------------------------------------------------------------

def test_aircraft_ranking_and_limit_are_forwarded():
    tracker = AircraftTracker()
    # Real Aircraft: NEAR is closer to the user, FAR is farther away.
    main.apply_states(tracker, [
        make_state("NEAR", 1000, longitude=23.01),
        make_state("FAR", 1000, longitude=23.5),
    ], 1000)
    client = make_dmz(make_internal_app(tracker=tracker))

    response = client.get("/aircraft", params={"rank": "nearest", "limit": 1})

    assert response.status_code == 200
    assert [plane["callsign"] for plane in response.json()] == ["NEAR"]
    assert response.headers["X-Total-Aircraft"] == "2"
    # The full aircraft record, predictions included, comes through.
    assert response.json()[0]["straight_trajectory"]


def test_get_endpoints_return_the_internal_responses():
    client = make_dmz()

    assert client.get("/source").json()["mode"] == "live"
    assert client.get("/recordings").json() == [
        {"name": "session.jsonl", "kind": "recording"}
    ]
    assert client.get("/events").json() == []
    assert client.get("/geofences").json() == []
    assert client.get("/aircraft").json() == []
    assert client.get("/aircraft").headers["X-Total-Aircraft"] == "0"


def test_stats_include_the_dmz_relay():
    class FakeRelay:
        def status(self):
            return {"running": True, "forwarded": 3, "failed": 0,
                    "last_forwarded_at": 5.0}

    stats = make_dmz(relay=FakeRelay()).get("/stats").json()

    assert stats["queue"]["running"] is True
    assert stats["relay"]["forwarded"] == 3


def test_dmz_sends_cors_headers_and_exposes_the_total():
    response = make_dmz().get(
        "/aircraft", headers={"Origin": "http://localhost:5173"}
    )

    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "x-total-aircraft" in response.headers["access-control-expose-headers"].lower()


# --- validation happens in the DMZ ----------------------------------------------

class RecordingHttp:
    """Records what reaches the internal server, so tests can prove nothing did."""

    def __init__(self):
        self.requests = []

    def request(self, method, path, **kwargs):
        self.requests.append((method, path))
        raise AssertionError("invalid request reached the internal server")

    def close(self):
        pass


def make_guarded_dmz():
    http = RecordingHttp()
    internal = InternalClient(token=TOKEN, http=http)
    app = dmz_server.create_app(internal=internal, api_key=API_KEY)
    return TestClient(app), http


@pytest.mark.parametrize(
    "method, path, kwargs",
    [
        ("GET", "/aircraft", {"params": {"rank": "loudest"}}),
        ("GET", "/aircraft", {"params": {"limit": 0}}),
        ("GET", "/aircraft", {"params": {"limit": 1001}}),
        ("GET", "/events", {"params": {"limit": 500}}),
        ("POST", "/source/replay", {"json": {"recording": "../secret.jsonl"}}),
        ("POST", "/source/replay", {"json": {"recording": "a/b.jsonl"}}),
        ("POST", "/source/replay", {"json": {"recording": "a\\b.jsonl"}}),
        ("POST", "/source/replay", {"json": {"recording": ".hidden"}}),
        ("POST", "/source/replay", {"json": {"recording": ""}}),
        ("POST", "/source/replay", {"json": {"recording": "a.jsonl", "speed": 1000}}),
        ("POST", "/source/replay/speed", {"json": {"speed": 0}}),
        ("POST", "/source/replay/speed", {"json": {}}),
    ],
)
def test_invalid_requests_are_rejected_before_forwarding(method, path, kwargs):
    client, http = make_guarded_dmz()

    response = client.request(
        method, path, headers={"X-API-Key": API_KEY}, **kwargs
    )

    assert response.status_code == 422
    assert http.requests == []


# --- authentication -----------------------------------------------------------

@pytest.mark.parametrize(
    "path, body",
    [
        ("/source/live", None),
        ("/source/replay", {"recording": "session.jsonl"}),
        ("/source/replay/speed", {"speed": 2}),
    ],
)
def test_source_changes_need_the_api_key(path, body):
    polling = FakePolling()
    client = make_dmz(make_internal_app(polling=polling))

    assert client.post(path, json=body).status_code == 401
    assert client.post(
        path, json=body, headers={"X-API-Key": "wrong"}
    ).status_code == 401
    assert polling.calls == []

    assert client.post(
        path, json=body, headers={"X-API-Key": API_KEY}
    ).status_code == 200
    assert len(polling.calls) == 1


def test_source_changes_are_disabled_without_a_configured_key(monkeypatch):
    monkeypatch.setattr(config, "DMZ_API_KEY", None)
    polling = FakePolling()
    internal = internal_client_for(make_internal_app(polling=polling))
    client = TestClient(dmz_server.create_app(internal=internal))

    response = client.post("/source/live", headers={"X-API-Key": "anything"})

    assert response.status_code == 403
    assert polling.calls == []


def test_replay_request_is_forwarded_with_its_settings():
    polling = FakePolling()
    client = make_dmz(make_internal_app(polling=polling))

    client.post(
        "/source/replay",
        json={"recording": "session.jsonl", "speed": 5, "loop": True},
        headers={"X-API-Key": API_KEY},
    )

    assert polling.calls == [("replay", "session.jsonl", 5.0, True)]


def test_internal_server_rejects_the_dmz_without_the_right_token():
    internal_app = make_internal_app()

    direct = TestClient(internal_app)
    assert direct.get("/aircraft").status_code == 401

    # A DMZ configured with the wrong token gets a 502, not the details.
    response = make_dmz(internal_app, token="not-the-token").get("/aircraft")
    assert response.status_code == 502
    assert "token" not in response.text.lower()


# --- error translation -----------------------------------------------------------

def test_unreachable_internal_server_is_a_clean_503():
    internal = InternalClient(token=TOKEN, http=UnreachableHttp())
    client = TestClient(dmz_server.create_app(internal=internal, api_key=API_KEY))

    for path in ("/aircraft", "/source", "/stats"):
        response = client.get(path)
        assert response.status_code == 503
        assert response.json()["detail"] == (
            "The tracker service is unavailable; try again shortly"
        )


@pytest.mark.parametrize(
    "error_factory, status",
    [
        (lambda: SourceBusyError("busy, try again"), 503),
        (lambda: ValueError("bad speed"), 400),
    ],
)
def test_internal_errors_keep_their_status_and_message(error_factory, status):
    error = error_factory()
    polling = FakePolling(error=error)
    client = make_dmz(make_internal_app(polling=polling))

    response = client.post("/source/live", headers={"X-API-Key": API_KEY})

    assert response.status_code == status
    assert response.json()["detail"] == str(error)


def test_unexpected_internal_failure_becomes_502():
    class BrokenHttp:
        def request(self, *args, **kwargs):
            return httpx.Response(500, text="Internal Server Error")

        def close(self):
            pass

    internal = InternalClient(token=TOKEN, http=BrokenHttp())
    client = TestClient(dmz_server.create_app(internal=internal, api_key=API_KEY))

    response = client.get("/source")

    assert response.status_code == 502


# --- OpenSky relay ---------------------------------------------------------------

class FakeOpenSky:
    authenticated = False

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.closed = False

    def get_states(self, bounding_box=None):
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def seconds_until_next_poll(self):
        return 15

    def close(self):
        self.closed = True


def test_relay_forwards_opensky_responses_to_the_internal_feed():
    internal_app = make_internal_app()
    opensky = FakeOpenSky([(1000, [make_state("RLY1", 1000)])])
    relay = OpenSkyRelay(opensky, internal_client_for(internal_app))

    wait = relay.run_once()

    assert wait == 15
    assert internal_app.state.services.feed.pop(timeout=0) == (
        1000, [make_state("RLY1", 1000)]
    )
    assert relay.status()["forwarded"] == 1


def test_relay_does_not_call_opensky_during_a_replay():
    polling = FakePolling()
    polling.is_replaying = True
    opensky = FakeOpenSky([])
    relay = OpenSkyRelay(
        opensky, internal_client_for(make_internal_app(polling=polling)),
        idle_check_seconds=2,
    )

    assert relay.run_once() == 2
    assert opensky.calls == 0


def test_relay_backs_off_on_rate_limit():
    opensky = FakeOpenSky([OpenSkyRateLimitError(120)])
    relay = OpenSkyRelay(opensky, internal_client_for(make_internal_app()))

    assert relay.run_once() == 120


def test_relay_survives_an_unreachable_internal_server():
    opensky = FakeOpenSky([])
    relay = OpenSkyRelay(
        opensky, InternalClient(token=TOKEN, http=UnreachableHttp()),
        idle_check_seconds=2,
    )

    assert relay.run_once() == 2
    assert opensky.calls == 0


def test_relay_counts_refused_forwards():
    internal_app = make_internal_app()
    for _ in range(config.BROKER_FEED_MAX_PENDING):
        internal_app.state.services.feed.push(1, [])
    relay = OpenSkyRelay(
        FakeOpenSky([(1000, [])]), internal_client_for(internal_app)
    )

    relay.run_once()

    assert relay.status()["failed"] == 1
    assert relay.status()["forwarded"] == 0


# --- both tiers end to end -----------------------------------------------------------

@pytest.fixture
def isolated_logging(tmp_path):
    LoggingService.reset()
    LoggingService.initialize(log_dir=tmp_path)
    yield
    LoggingService.reset()


def test_opensky_data_flows_through_both_tiers_to_the_browser(isolated_logging):
    """
    OpenSky (fake) -> DMZ relay -> POST /internal/ingest -> BrokerFeed ->
    polling thread -> OpenSkyAdapter -> CommandBatch -> TrackerWorker ->
    tracker -> internal GET /aircraft -> DMZ GET /aircraft.
    """
    services = internal_server.build_services()
    services.polling.start()

    try:
        internal_app = internal_server.create_app(services, token=TOKEN)
        internal = internal_client_for(internal_app)
        dmz = TestClient(dmz_server.create_app(internal=internal, api_key=API_KEY))
        relay = OpenSkyRelay(
            FakeOpenSky([(1000, [make_state("E2E1", 1000)])]), internal
        )

        relay.run_once()

        planes = []
        for _ in range(300):
            planes = dmz.get("/aircraft").json()
            if planes:
                break
            services.polling._stop_event.wait(0.01)

        assert [plane["callsign"] for plane in planes] == ["E2E1"]
        assert dmz.get("/stats").json()["queue"]["processed"] >= 1
    finally:
        services.polling.stop()
