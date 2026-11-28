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

![Architecture diagram](docs/architecture.png)

A polling thread fetches states from OpenSky (or a recording), the adapter turns them into provider-neutral observations, and each poll becomes one batch of commands. A single worker thread applies those batches to the `AircraftTracker`. The FastAPI app serves the tracker's contents, and the frontend polls it every 5 s.

| Pattern | Where |
|---|---|
| Strategy (ranking) | [ranking_strategies.py](ranking_strategies.py) — nearest, fastest approach, predicted approach |
| Strategy (prediction) | [prediction_strategies.py](prediction_strategies.py), used by [trajectory_predictor.py](trajectory_predictor.py) |
| State | [aircraft_state.py](aircraft_state.py) — Observed → Missing → Removed |
| Observer | [tracker_observers.py](tracker_observers.py) — statistics, accuracy, geofences, closest approach |
| Command (+ macro) | [commands.py](commands.py) — one `CommandBatch` per poll |
| Producer / Consumer | [command_queue.py](command_queue.py) — `TrackerWorker` |
| Adapter | [opensky_adapter.py](opensky_adapter.py) — OpenSky arrays → `AircraftObservation` |
| Simple Factory | [aircraft_factory.py](aircraft_factory.py) |
| Singleton | [logging_service.py](logging_service.py) |

[docs/command_batch.svg](docs/command_batch.svg) shows how a single poll is applied. [CLAUDE.md](CLAUDE.md) has a detailed module-by-module walkthrough.

## Getting started

### Requirements

- Python 3.14
- Node.js and npm (for the dashboard)

### Backend

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn api:app --reload        # API on http://127.0.0.1:8000, starts polling
```

### Frontend

```bash
cd frontend
npm install
npm run dev                               # dashboard on http://localhost:5173
```

The dashboard expects the API at `http://127.0.0.1:8000`; set `VITE_API_URL` to change it. The API only accepts browser requests from port 5173 (`localhost` or `127.0.0.1`).

### OpenSky credentials (optional)

Without credentials, OpenSky allows 400 requests a day. At the default 15 s interval that runs out after about 100 minutes, after which the poller waits for the quota to refill. With an [OpenSky account](https://opensky-network.org/) you get 4000 a day:

```bash
export OPENSKY_CLIENT_ID=...
export OPENSKY_CLIENT_SECRET=...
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

The observer position, bounding box, geofences and size limits are set directly in `config.py`.

## Recording and replay

```bash
.venv/bin/python record_opensky.py --hours 6          # writes data/recordings/*.jsonl
.venv/bin/python collect_opensky.py                   # appends observations to data/opensky_observations.csv
.venv/bin/python record_opensky.py --from-csv data/opensky_observations.csv

JACOBSKY_REPLAY=data/recordings/FILE.jsonl .venv/bin/uvicorn api:app
```

You can also switch between live data and any recording (including collector CSVs) from the dashboard's replay controls. Recording and the API each use OpenSky credits, so running both at once doubles usage.

## API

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

Interactive docs are at `http://127.0.0.1:8000/docs` while the API runs.

Units: altitude in feet, speed in mph, distance in statute miles.

## Development

```bash
.venv/bin/python -m pytest -q          # backend tests
.venv/bin/ruff check .                 # lint
.venv/bin/python main.py               # polling loop only, no API

cd frontend && npm run lint && npm run build
```

## Project layout

```
api.py                  FastAPI app and endpoints
polling_service.py      owns the polling thread, worker and data source
main.py                 polling loop (producer); builds a command batch per poll
opensky_client.py       OpenSky HTTP client (OAuth, rate limits, response checks)
replay_client.py        drop-in client that replays a recording
aircraft*.py            aircraft model, lifecycle states, factory, tracker
calculator.py           geodesy and motion math
frontend/               React + TypeScript + Leaflet dashboard
tests/                  pytest suite
docs/                   architecture diagrams and the pre-refactor baseline
```

Runtime output (`data/`, `logs/`) is not committed.
