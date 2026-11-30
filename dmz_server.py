"""
DMZ server: the outer tier of the two-tier deployment, and the only
process the outside world talks to.

    Browser --HTTP--> DMZ server --X-Internal-Token--> internal server
                          |
                          +--> OpenSky API (OpenSkyRelay)

Its jobs:
- client-facing HTTP: the dashboard's public API and CORS;
- authentication: changing the data source needs the X-API-Key;
- validation: every request is checked here before it is forwarded;
- protocol translation: requests become authenticated calls to the
  internal server (InternalClient), and its failures become clean
  public errors (503 when it is down, 502 when it misbehaves);
- the OpenSky connection: OpenSkyRelay fetches live data and forwards it.

It holds no tracker, commands, predictions or observers, and must not
import them (tests/test_dmz_server.py checks this). Everything it knows
about aircraft it gets from the internal server.

Run with `uvicorn dmz_server:app --port 8000` (or run_servers.py).
"""

import hmac
import logging
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import config
from internal_client import InternalClient, InternalServiceUnavailableError
from logging_service import LoggingService
from opensky_client import OpenSkyClient
from opensky_relay import OpenSkyRelay

logger = logging.getLogger(__name__)

# Must match RANKING_STRATEGIES on the internal server (a test checks).
RankOption = Literal["nearest", "fastest", "predicted"]

router = APIRouter()


def create_app(internal=None, api_key=None, relay=None):
    """
    Build the DMZ app.

    Without `internal`, startup creates the InternalClient from config
    and starts the OpenSky relay. With one (tests), it is used as given
    and nothing is started; `relay` may then be passed for its stats.

    api_key: the key POST /source/* requires (default config.DMZ_API_KEY).
    Without one, source changes are refused.
    """
    api_key = api_key if api_key is not None else config.DMZ_API_KEY

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if internal is not None:
            yield
            return

        LoggingService.initialize(log_name="dmz")
        # Raises without a token, so the DMZ never runs unauthenticated.
        app.state.internal = InternalClient()
        app.state.relay = OpenSkyRelay(OpenSkyClient(), app.state.internal).start()

        if api_key is None:
            logger.warning(
                "JACOBSKY_API_KEY is not set; data source changes are disabled"
            )

        try:
            yield
        finally:
            app.state.relay.stop()
            app.state.internal.close()
            LoggingService.reset()

    app = FastAPI(title="JacobSky API", lifespan=lifespan)
    app.state.internal = internal
    app.state.relay = relay
    app.state.api_key = api_key
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
        # Lets the dashboard read how many aircraft exist beyond the cap.
        expose_headers=["X-Total-Aircraft"],
    )
    app.include_router(router)
    return app


# --- dependencies --------------------------------------------------------------

def get_internal(request: Request) -> InternalClient:
    return request.app.state.internal


def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None),
):
    expected = request.app.state.api_key

    if expected is None:
        raise HTTPException(
            status_code=403,
            detail="Changing the data source is disabled on this server",
        )

    if x_api_key is None or not hmac.compare_digest(
        x_api_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Missing or invalid API key")


Internal = Depends(get_internal)
ApiKey = Depends(require_api_key)


# --- forwarding ------------------------------------------------------------------

def _forward(internal, method, path, params=None, json=None):
    """
    Call the internal server and return its response if it succeeded.
    Its failures are translated for the public client:
    - unreachable: 503, try again;
    - token refused (401/403): 502, logged, because that is a
      deployment error the browser must not learn details of;
    - other 4xx and 503: passed on with the internal message;
    - other 5xx: 502.
    """
    try:
        reply = internal.request(method, path, params=params, json=json)
    except InternalServiceUnavailableError as error:
        logger.warning("%s", error)
        raise HTTPException(
            status_code=503,
            detail="The tracker service is unavailable; try again shortly",
        )

    status = reply.status_code

    if status < 400:
        return reply

    if status in (401, 403):
        logger.error("The internal server refused the DMZ's service token")
        raise HTTPException(
            status_code=502, detail="The tracker service rejected the request"
        )

    if status < 500 or status == 503:
        raise HTTPException(status_code=status, detail=_detail(reply))

    logger.error("Internal server error %d on %s %s", status, method, path)
    raise HTTPException(
        status_code=502, detail="The tracker service failed to handle the request"
    )


def _detail(reply):
    try:
        detail = reply.json().get("detail")
    except (ValueError, AttributeError):
        detail = None

    return detail if isinstance(detail, str) else "Invalid request"


# --- public endpoints --------------------------------------------------------------

@router.get("/")
def root():
    return {"message": "JacobSky API is running"}


@router.get("/aircraft")
def get_aircraft(
    rank: RankOption | None = None,
    limit: int = Query(
        default=config.MAX_AIRCRAFT_PER_RESPONSE,
        ge=1,
        le=config.MAX_AIRCRAFT_PER_RESPONSE,
    ),
    internal: InternalClient = Internal,
):
    params = {"limit": limit}

    if rank is not None:
        params["rank"] = rank

    reply = _forward(internal, "GET", "/aircraft", params=params)

    # Passed through as received: the body can be large and is already JSON.
    return Response(
        content=reply.content,
        media_type="application/json",
        headers={"X-Total-Aircraft": reply.headers.get("X-Total-Aircraft", "0")},
    )


@router.get("/source")
def get_source(internal: InternalClient = Internal):
    return _forward(internal, "GET", "/source").json()


@router.get("/recordings")
def get_recordings(internal: InternalClient = Internal):
    return _forward(internal, "GET", "/recordings").json()


class ReplayRequest(BaseModel):
    # A file name from GET /recordings: no path separators, and not
    # starting with "." (so no "..", and no hidden files).
    recording: str = Field(
        min_length=1, max_length=200, pattern=r"^[^/\\.][^/\\]*$"
    )
    speed: float = Field(
        default=1.0, ge=config.MIN_REPLAY_SPEED, le=config.MAX_REPLAY_SPEED
    )
    loop: bool = False


class SpeedRequest(BaseModel):
    speed: float = Field(ge=config.MIN_REPLAY_SPEED, le=config.MAX_REPLAY_SPEED)


@router.post("/source/replay", dependencies=[ApiKey])
def start_replay(request: ReplayRequest, internal: InternalClient = Internal):
    return _forward(
        internal, "POST", "/source/replay", json=request.model_dump()
    ).json()


@router.post("/source/replay/speed", dependencies=[ApiKey])
def set_replay_speed(request: SpeedRequest, internal: InternalClient = Internal):
    return _forward(
        internal, "POST", "/source/replay/speed", json=request.model_dump()
    ).json()


@router.post("/source/live", dependencies=[ApiKey])
def go_live(internal: InternalClient = Internal):
    return _forward(internal, "POST", "/source/live").json()


@router.get("/stats")
def get_stats(request: Request, internal: InternalClient = Internal):
    stats = _forward(internal, "GET", "/stats").json()
    relay = request.app.state.relay
    # The DMZ's own part: how the OpenSky forwarding is doing.
    stats["relay"] = relay.status() if relay is not None else None
    return stats


@router.get("/events")
def get_events(
    limit: int = Query(default=50, ge=1, le=200),
    internal: InternalClient = Internal,
):
    return _forward(internal, "GET", "/events", params={"limit": limit}).json()


@router.get("/geofences")
def get_geofences(internal: InternalClient = Internal):
    return _forward(internal, "GET", "/geofences").json()


# The app uvicorn serves: `uvicorn dmz_server:app`.
app = create_app()
