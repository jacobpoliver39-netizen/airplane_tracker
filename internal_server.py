"""
Internal tracker server: the inner tier of the two-tier deployment.

It holds the tracker, the command queue and worker, the aircraft state
machine, the observers, the prediction engine and record/replay. It is
not meant to be reached from outside: it listens on the loopback
interface (run_servers.py), has no CORS, and every request must carry
the shared X-Internal-Token. Browsers talk to dmz_server.py, which
validates their requests and forwards them here. Live OpenSky data
arrives the same way, pushed by the DMZ to POST /internal/ingest.

No module-level tracker: build_services() creates the tracker, the
polling service and the observers when the app starts, and endpoints
receive them through FastAPI's dependency injection (Depends). Tests
pass their own AppServices and token to create_app().

Run with `uvicorn internal_server:app --host 127.0.0.1 --port 8001`.
"""

import hmac
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal

from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel, Field

import config
from aircraft_tracker import AircraftTracker
from broker_feed import BrokerFeed, BrokerFeedClient, BrokerFeedFullError
from logging_service import LoggingService
from opensky_client import parse_states_response
from polling_service import (
    PollingService,
    RecordingNotFoundError,
    SourceBusyError,
)
from ranking_strategies import RANKING_STRATEGIES
from tracker_observers import TrackerObservers, attach_default_observers
from trajectory_predictor import DEFAULT_PREDICTOR


@dataclass
class AppServices:
    """Everything the endpoints need, created once per running app."""

    tracker: AircraftTracker
    # Owns the polling thread and the current data source (live or replay).
    polling: PollingService
    # Statistics, prediction accuracy, geofences and closest-approach
    # alerts, fed by tracker events rather than by polling the tracker.
    observers: TrackerObservers
    # Live OpenSky responses forwarded by the DMZ, read by the polling
    # thread through a BrokerFeedClient while the source is live.
    feed: BrokerFeed = field(default_factory=BrokerFeed)


def build_services():
    tracker = AircraftTracker()
    feed = BrokerFeed()
    return AppServices(
        tracker=tracker,
        # Live mode reads what the DMZ forwards instead of calling
        # OpenSky; replays work exactly as before.
        polling=PollingService(
            tracker, live_client_factory=lambda: BrokerFeedClient(feed)
        ),
        observers=attach_default_observers(tracker),
        feed=feed,
    )


def get_services(request: Request) -> AppServices:
    return request.app.state.services


def require_internal_token(
    request: Request,
    x_internal_token: str | None = Header(default=None),
):
    """Refuse any request that does not carry the shared service token."""
    expected = request.app.state.internal_token

    if (
        expected is None
        or x_internal_token is None
        or not hmac.compare_digest(
            x_internal_token.encode("utf-8"), expected.encode("utf-8")
        )
    ):
        raise HTTPException(status_code=401, detail="Invalid service token")


Services = Depends(get_services)

# Every route, including /, requires the token.
router = APIRouter(dependencies=[Depends(require_internal_token)])


def create_app(services=None, token=None):
    """
    Build the FastAPI app. Without `services`, they are built at startup
    and polling runs for the app's lifetime. With `services` (tests),
    they are used as given and nothing is started.

    token: the shared secret callers must send as X-Internal-Token
    (default config.INTERNAL_TOKEN). Without one every request is
    refused, and a real start (no `services`) fails.
    """
    token = token if token is not None else config.INTERNAL_TOKEN

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if services is not None:
            yield
            return

        if token is None:
            raise RuntimeError(
                "JACOBSKY_INTERNAL_TOKEN is not set; the internal server "
                "will not start without it (run_servers.py sets one)"
            )

        LoggingService.initialize(log_name="internal")
        app.state.services = build_services()
        app.state.services.polling.start()

        try:
            yield
        finally:
            app.state.services.polling.stop()
            LoggingService.reset()

    # No CORS middleware: browsers never call this server directly.
    app = FastAPI(title="JacobSky internal tracker server", lifespan=lifespan)
    app.state.services = services
    app.state.internal_token = token
    app.include_router(router)
    return app


@router.get("/")
def root():
    return {"message": "JacobSky internal tracker server is running"}


# --- live data forwarded by the DMZ -------------------------------------------

# The raw OpenSky JSON object; its shape is checked in the endpoint.
OpenSkyPayload = Body(...)


@router.post("/internal/ingest", status_code=202)
def ingest(payload: dict = OpenSkyPayload, services: AppServices = Services):
    """
    Accept one raw OpenSky /states/all response fetched by the DMZ. It
    is applied by the polling thread through the usual
    OpenSkyAdapter -> CommandBatch -> TrackerWorker path.
    """
    if services.polling.is_replaying:
        raise HTTPException(
            status_code=409, detail="A replay is running; live data is not used"
        )

    try:
        response_time, states = parse_states_response(payload)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))

    try:
        services.feed.push(response_time, states)
    except BrokerFeedFullError as error:
        raise HTTPException(status_code=503, detail=str(error))

    return {"accepted": True, "pending": services.feed.pending}


TRAJECTORY_STEP_SECONDS = 5


def _round_or_none(value, digits=2):
    return None if value is None else round(value, digits)


def serialize_aircraft(plane, predictor=DEFAULT_PREDICTOR):
    straight_approach = predictor.nearest_approach(plane, "straight")
    curved_approach = predictor.nearest_approach(plane, "curved")

    if straight_approach is None:
        straight_distance, straight_time = None, None
    else:
        straight_distance, straight_time = straight_approach

    if curved_approach is None:
        curved_distance, curved_time = None, None
    else:
        curved_distance, curved_time = curved_approach

    return {
        "id": plane.callsign,
        "callsign": plane.callsign,
        # "observed", or "missing" while waiting out the grace period.
        "state": plane.lifecycle.name,
        "latitude": plane.latitude,
        "longitude": plane.longitude,
        "altitude": plane.altitude,
        "speed": plane.velocity,
        "heading": plane.heading,
        "distance": _round_or_none(plane.distance_from_user),
        "nearest_distance": _round_or_none(straight_distance),
        "nearest_distance_time": straight_time,
        "curved_nearest_distance": _round_or_none(curved_distance),
        "curved_nearest_distance_time": curved_time,
        # Position time (Unix seconds). Trajectory points start at this
        # position and are TRAJECTORY_STEP_SECONDS apart, which lets the
        # frontend animate each aircraft along its predicted path.
        "timestamp": plane.timestamp,
        "trajectory_step_seconds": TRAJECTORY_STEP_SECONDS,
        "straight_trajectory": predictor.trajectory(
            plane, "straight", sample_interval_seconds=TRAJECTORY_STEP_SECONDS
        ),
        "curved_trajectory": predictor.trajectory(
            plane, "curved", sample_interval_seconds=TRAJECTORY_STEP_SECONDS
        ),
    }


@router.get("/aircraft")
def get_aircraft(
    response: Response,
    rank: Literal["nearest", "fastest", "predicted"] | None = None,
    limit: int = Query(
        default=config.MAX_AIRCRAFT_PER_RESPONSE,
        ge=1,
        le=config.MAX_AIRCRAFT_PER_RESPONSE,
    ),
    services: AppServices = Services,
):
    """
    Return up to `limit` tracked aircraft (at most
    config.MAX_AIRCRAFT_PER_RESPONSE), ranked by `rank` (a RANKING_STRATEGIES
    key; without it, the tracker's default strategy). The
    X-Total-Aircraft header gives how many are tracked in total.
    """
    strategy = RANKING_STRATEGIES[rank] if rank is not None else None
    tracker = services.tracker

    # Hold the tracker lock so the worker thread cannot change an
    # aircraft's history while it is being read.
    with tracker.lock:
        ranked = list(tracker.get_sorted_aircrafts(strategy).values())
        response.headers["X-Total-Aircraft"] = str(len(ranked))
        return [serialize_aircraft(plane) for plane in ranked[:limit]]


# --- data source: live or replay -------------------------------------------

class ReplayRequest(BaseModel):
    recording: str
    speed: float = Field(
        default=1.0, ge=config.MIN_REPLAY_SPEED, le=config.MAX_REPLAY_SPEED
    )
    loop: bool = False


class SpeedRequest(BaseModel):
    speed: float = Field(ge=config.MIN_REPLAY_SPEED, le=config.MAX_REPLAY_SPEED)


@router.get("/source")
def get_source(services: AppServices = Services):
    """
    Current data source. `clock.now` is the time the aircraft timestamps
    are on (ahead of the wall clock in a sped-up replay) and
    `clock.speed` how fast it runs, so the map can animate to match.
    """
    return services.polling.status()


@router.get("/recordings")
def get_recordings(services: AppServices = Services):
    return services.polling.list_recordings()


@router.post("/source/replay")
def start_replay(request: ReplayRequest, services: AppServices = Services):
    return _switch(
        services.polling.start_replay,
        request.recording,
        speed=request.speed,
        loop=request.loop,
    )


@router.post("/source/replay/speed")
def set_replay_speed(request: SpeedRequest, services: AppServices = Services):
    return _switch(services.polling.set_speed, request.speed)


@router.post("/source/live")
def go_live(services: AppServices = Services):
    return _switch(services.polling.go_live)


def _switch(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error))
    except SourceBusyError as error:
        raise HTTPException(status_code=503, detail=str(error))
    except ValueError as error:
        # Bad speed, speed change while live, or an unreadable recording.
        raise HTTPException(status_code=400, detail=str(error))


# --- observers: statistics, accuracy and alerts ------------------------------

@router.get("/stats")
def get_stats(services: AppServices = Services):
    """Tracker statistics, command queue health and the data source."""
    source = services.polling.status()

    return {
        "tracker": services.observers.statistics.summary(),
        "queue": services.polling.worker_status(),
        "source": {
            "mode": source["mode"],
            "recording": source["recording"],
            "speed": source["speed"],
            "progress": source["progress"],
        },
        "prediction_accuracy": services.observers.accuracy.summary(),
    }


@router.get("/events")
def get_events(
    limit: int = Query(default=50, ge=1, le=200),
    services: AppServices = Services,
):
    """Recent geofence and closest-approach events, newest first."""
    return services.observers.events.recent(limit)


@router.get("/geofences")
def get_geofences(services: AppServices = Services):
    return [fence.summary() for fence in services.observers.geofences]


# The app uvicorn serves: `uvicorn internal_server:app`.
app = create_app()
