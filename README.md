# JacobSky

A live aircraft tracker for the sky over Thessaloniki, Greece. JacobSky polls the [OpenSky Network](https://opensky-network.org/) for aircraft near a fixed observer position (ACT Campus, lon 23.0 / lat 40.6), predicts where each plane is heading, and shows everything on an animated React + Leaflet map.

It is also a course project on object-oriented design patterns: the backend was refactored from a simpler design (recorded in [docs/baseline.md](docs/baseline.md)) into the structure described below.

## Features

- **Live map** of every aircraft in a ~2° × 2° box around Thessaloniki. Planes move smoothly between polls along their predicted path.
- **Trajectory prediction**: a straight-line projection and a curved one (constant turn rate and velocity), each drawn on the map. A third, history-fitted model is scored but not drawn.
- **Prediction accuracy**: every new position report is compared with what each model predicted, split by turning vs. straight flight.
- **Ranking**: sort aircraft by current distance, fastest approach, or predicted closest approach.
- **Events**: geofence enter/exit and close-pass alerts in a live feed.
- **Record and replay**: save live OpenSky sessions and replay them at 0.25×–120× from the dashboard, without spending API credits.

## Architecture

The backend runs as two servers:

```
Browser ──HTTP──▶ DMZ server (:8000) ──X-Internal-Token──▶ Internal server (127.0.0.1:8001)
                      │                                     tracker · command queue · worker
                      └──▶ OpenSky API                      states · observers · predictions
                                                            record / replay
```

- **DMZ server** ([dmz_server.py](dmz_server.py)) is the only process the outside world talks to. It serves the dashboard's HTTP API (with CORS), authenticates source changes (`X-API-Key`), validates every request before forwarding it, and translates internal failures into clean public errors (503 when the internal server is down). It is also the only code that calls OpenSky: [opensky_relay.py](opensky_relay.py) fetches live states and forwards each response to the internal server. It holds no tracker or aircraft logic, and a test checks that it doesn't import any.
- **Internal server** ([internal_server.py](internal_server.py)) holds everything else. It listens on the loopback interface only, has no CORS, and refuses any request without the shared service token. Live responses forwarded by the DMZ arrive at `POST /internal/ingest` and go through a [broker_feed.py](broker_feed.py) client, a drop-in for the OpenSky client. So live data and replays take the same path: adapter → command batch → queue → worker → tracker.

Inside the internal server, the polling thread reads states (forwarded live data, or a recording), the adapter turns them into provider-neutral observations, and each poll becomes one batch of commands. A single worker thread applies those batches to the `AircraftTracker`. The frontend polls the DMZ every 5 s (every 500 ms during a replay), and the DMZ passes the internal server's aircraft JSON through unchanged.

During a replay the relay stops fetching from OpenSky, so no credits are spent, and the internal server refuses forwarded live data (409).

[JacobSky_Two_Tier_Flow.pptx](JacobSky_Two_Tier_Flow.pptx) follows one position report through both tiers step by step.

![Architecture diagram](docs/architecture.png)

The diagram shows every component by tier, with the design pattern each one implements; orange marks the trust boundary and the two kinds of traffic that cross it. The source is [docs/architecture.svg](docs/architecture.svg).

| Pattern | Where |
|---|---|
| Strategy (ranking) | [ranking_strategies.py](ranking_strategies.py) — nearest, fastest approach, predicted approach |
| Strategy (prediction) | [prediction_strategies.py](prediction_strategies.py), used by [trajectory_predictor.py](trajectory_predictor.py) |
| State | [aircraft_state.py](aircraft_state.py) — Observed → Missing → Removed |
| Observer | [tracker_observers.py](tracker_observers.py) — statistics, accuracy, geofences, closest approach |
| Command (+ macro) | [commands.py](commands.py) — one `CommandBatch` per poll |
| Producer / Consumer | [command_queue.py](command_queue.py) — `TrackerWorker` |
| Proxy (remote) | [internal_client.py](internal_client.py) — the DMZ's authenticated view of the internal server |
| Adapter | [opensky_adapter.py](opensky_adapter.py) — OpenSky arrays → `AircraftObservation` |
| Simple Factory | [aircraft_factory.py](aircraft_factory.py) |
| Singleton | [logging_service.py](logging_service.py) |

[docs/command_batch.svg](docs/command_batch.svg) shows how a single poll is applied. [JacobSky_Update_Flow.pptx](JacobSky_Update_Flow.pptx) and [JacobSky_OO_Design_Patterns.pptx](JacobSky_OO_Design_Patterns.pptx) walk through the patterns as they were before the split. [CLAUDE.md](CLAUDE.md) has a detailed module-by-module walkthrough.

## Getting started

### Requirements

- Python 3.14
- Node.js and npm (for the dashboard)

### Backend

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
echo JACOBSKY_API_KEY=choose-a-key > .env   # needed to switch live/replay from the dashboard
.venv/bin/python run_servers.py           # DMZ on http://127.0.0.1:8000, internal on 127.0.0.1:8001
```

`run_servers.py` loads `KEY=value` lines from `.env` in the repo root (gitignored) before starting, so any setting in the table below can go there; variables already set in the shell win. It starts both servers with a fresh random service token and stops both on Ctrl+C, or as soon as either one exits. `--dmz-host` and `--dmz-port` change where the DMZ listens (for example `--dmz-host 0.0.0.0` to reach it from another machine); the internal server always stays on its own host and port. If you see `address already in use`, another copy is still running: stop it first.

Only `run_servers.py` reads `.env`, so when you run the servers separately, export the settings yourself. To run them separately, give both the same `JACOBSKY_INTERNAL_TOKEN`:

```bash
export JACOBSKY_INTERNAL_TOKEN=some-long-random-secret
.venv/bin/uvicorn internal_server:app --host 127.0.0.1 --port 8001
.venv/bin/uvicorn dmz_server:app --port 8000
```

### Frontend

```bash
cd frontend
npm install
npm run dev                               # dashboard on http://localhost:5173
```

The dashboard expects the DMZ server at `http://127.0.0.1:8000`; set `VITE_API_URL` to change it. The DMZ only accepts browser requests from port 5173 (`localhost` or `127.0.0.1`). To switch between live data and replays, put the same key as `JACOBSKY_API_KEY` in `frontend/.env.local`:

```
VITE_API_KEY=choose-a-key
```

### OpenSky credentials (optional)

Without credentials, OpenSky allows 400 requests a day. At the default 15 s interval that runs out after about 100 minutes, after which the DMZ's relay backs off until the quota refills. With an [OpenSky account](https://opensky-network.org/) you get 4000 a day. Only the DMZ uses the credentials; put them in `.env` or export them:

```bash
OPENSKY_CLIENT_ID=...
OPENSKY_CLIENT_SECRET=...
```

## Configuration

All settings live in [config.py](config.py) with defaults. These can be overridden from the environment (invalid values stop startup with an error naming the variable):

| Variable | Default | Meaning |
|---|---|---|
| `OPENSKY_CLIENT_ID` / `OPENSKY_CLIENT_SECRET` | unset | OAuth2 client credentials |
| `JACOBSKY_POLL_INTERVAL` | 15 s (30 s with credentials) | Seconds between polls |
| `JACOBSKY_REPLAY` | unset | Recording file to replay instead of polling live |
| `JACOBSKY_REPLAY_SPEED` | 1.0 | Replay speed, 0.25–120 |
| `JACOBSKY_REPLAY_START` | 0 | Seconds into the recording to start from |
| `JACOBSKY_REPLAY_LOOP` | false | Restart the recording when it ends |
| `JACOBSKY_INTERNAL_TOKEN` | unset (random from `run_servers.py`) | Shared secret between the DMZ and internal servers; both refuse to start without it |
| `JACOBSKY_INTERNAL_HOST` / `_PORT` / `_URL` | 127.0.0.1 / 8001 | Where the internal server listens and where the DMZ finds it |
| `JACOBSKY_INTERNAL_TIMEOUT` | 10 s | Timeout for one DMZ → internal request |
| `JACOBSKY_API_KEY` | unset | Key for `POST /source/*`; without it the DMZ refuses source changes |

The observer position, bounding box, geofences, size limits and the BrokerFeed limits (`BROKER_FEED_MAX_PENDING`, 5 responses; `BROKER_FEED_WAIT_SECONDS`) are set directly in `config.py`.

## Recording and replay

```bash
.venv/bin/python record_opensky.py --hours 6          # writes data/recordings/*.jsonl
.venv/bin/python collect_opensky.py                   # appends observations to data/opensky_observations.csv
.venv/bin/python record_opensky.py --from-csv data/opensky_observations.csv

JACOBSKY_REPLAY=data/recordings/FILE.jsonl .venv/bin/python run_servers.py
```

You can also switch between live data and any recording (including collector CSVs) from the dashboard's replay controls. The recorder, the collector and the DMZ's relay each call OpenSky separately, so running a recorder alongside the servers doubles credit usage.

## API

The public API, served by the DMZ server. The `POST` endpoints need the `X-API-Key` header.

| Endpoint | Description |
|---|---|
| `GET /aircraft?rank=nearest\|fastest\|predicted&limit=` | Tracked aircraft with predicted trajectories. `X-Total-Aircraft` header gives the full count. |
| `GET /stats` | Tracker statistics, worker queue, data source and prediction accuracy |
| `GET /events?limit=` | Recent geofence and closest-approach events |
| `GET /geofences` | Configured geofences |
| `GET /source` · `GET /recordings` | Current data source and available recordings |
| `POST /source/replay` | Start a replay: `{recording, speed, loop}` |
| `POST /source/replay/speed` | Change replay speed: `{speed}` |
| `POST /source/live` | Switch back to live OpenSky data |

Interactive docs are at `http://127.0.0.1:8000/docs` while the DMZ runs. `GET /stats` on the DMZ also has a `relay` section: how many OpenSky responses it has forwarded, how many failed, and when the last one went through.

Units: altitude in feet, speed in mph, distance in statute miles.

Errors the DMZ returns:

| Status | When |
|---|---|
| 401 | `POST /source/*` without the right `X-API-Key` |
| 403 | `POST /source/*` when the server has no `JACOBSKY_API_KEY` set |
| 404 | Replay of a recording that isn't in `GET /recordings` |
| 422 | Invalid query or body (bad `rank` or `limit`, speed out of range, a recording name with a path in it); never forwarded to the internal server |
| 502 | The internal server rejected the service token, or failed unexpectedly |
| 503 | The internal server can't be reached; try again shortly |

The internal server has the same endpoints plus `POST /internal/ingest` (where the relay delivers OpenSky responses). It answers only on the loopback interface and only to requests carrying `X-Internal-Token`, so it isn't meant to be called directly.

## Development

```bash
.venv/bin/python -m pytest -q          # backend tests
.venv/bin/ruff check .                 # lint
.venv/bin/python main.py               # polling loop only, no API; calls OpenSky directly

cd frontend && npm run lint && npm run build
```

Each server writes its own daily log: `logs/jacobsky_dmz_YYYY-MM-DD.log` and `logs/jacobsky_internal_YYYY-MM-DD.log` (`main.py` alone writes `logs/jacobsky_YYYY-MM-DD.log`). Warnings and errors also go to the terminal.

## Project layout

```
dmz_server.py           public server: HTTP API, auth, validation, error translation
opensky_relay.py        DMZ's OpenSky poller; forwards responses to the internal server
internal_client.py      DMZ's authenticated client for the internal server (remote proxy)
internal_server.py      internal server: tracker, observers, predictions, source switching
broker_feed.py          internal server's live source: responses forwarded by the DMZ
run_servers.py          starts both servers with a shared random token; loads .env
config.py               all settings and their environment overrides
polling_service.py      owns the polling thread, worker and data source
main.py                 polling loop (producer); builds a command batch per poll
commands.py             update/remove commands and the per-poll CommandBatch
command_queue.py        TrackerWorker (consumer) and the immediate executor for tests
opensky_client.py       OpenSky HTTP client (OAuth, rate limits, response checks)
opensky_adapter.py      OpenSky state arrays -> AircraftObservation
replay_client.py        drop-in client that replays a recording
flight_recording.py     recording file format (JSON Lines)
record_opensky.py       records live OpenSky responses for replay
collect_opensky.py      standalone collector writing a CSV of observations
aircraft*.py            aircraft model, lifecycle states, factory, tracker
*_strategies.py         ranking and prediction strategies
tracker_observers.py    statistics, accuracy, geofence and closest-approach observers
calculator.py           geodesy and motion math
frontend/               React + TypeScript + Leaflet dashboard
tests/                  pytest suite
docs/                   component diagrams and the pre-refactor baseline
*.pptx                  course slides: design patterns, update flow, two-tier flow
```

Runtime output (`data/`, `logs/`) is not committed.
