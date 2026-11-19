# RTLS positioning engine

A tag on a pharmacy shelf can tell four fixed anchors how far away it is. This Python backend turns those distances into a point on the floor plan, keeps its history in PostgreSQL and streams each new position to the [RTLS frontend](https://github.com/chanuar/rtls-frontend).

## From radio to replay

1. **Measure.** A0 publishes a round of ultra-wideband (UWB) distances over MQTT. Each round carries the tag ID and a timestamp.
2. **Locate.** The engine uses the measured anchor coordinates and the tag's configured height to estimate its position in two dimensions. It rejects a poor fit before the Kalman filter updates the track.
3. **Replay.** FastAPI streams accepted positions at `/ws/positions`. A time range on `/positions/T0` retrieves a recorded route. `/heatmap` counts how many samples landed in each grid cell.

## Try it without the boards

Use Python 3.14.7 and Docker Compose. Start PostgreSQL and Mosquitto with `docker compose up -d`, then create a virtual environment with `python -m venv .venv`.

Activate the environment in each terminal. On Windows x64, install the pinned dependencies with `python -m pip install -r requirements.lock.txt`. On Linux or macOS, use `python -m pip install -r requirements.txt`.

| Terminal | Command | Job |
| --- | --- | --- |
| 1 | `python -m rtls.engine` | Listen for ranges and calculate positions |
| 2 | `python -m rtls.api` | Serve the local API and live stream |
| 3 | `python -m tools.simulator` | Move a synthetic tag through the anchor layout |

Open the [local API explorer](http://localhost:8000/docs). Check `/anchors` for A0 through A3 and `/tags` for T0. The simulator writes real database rows, so point it at a test database.

## Switch to hardware

The physical setup uses five Makerfabs MaUWB boards. Four anchors stay put and T0 travels with the object being tracked. Stop the simulator, measure your anchors and check the tag against known points before interpreting a route. The [hardware guide](HARDWARE.md) covers the current Wi-Fi firmware, the older USB gateway, MQTT messages and calibration.
