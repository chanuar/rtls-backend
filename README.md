# ![RTLS positioning engine](docs/header.svg)

Fixed ultra-wideband (UWB) anchors measure distances to a mobile tag. This Python service uses those ranges to estimate where the tag is on the pharmacy floor. PostgreSQL keeps the route for replay, and FastAPI streams accepted positions to the [RTLS floor plan](https://github.com/chanuar/rtls-frontend).

[Run the simulator](#run-the-simulator) · [Set up the physical boards](HARDWARE.md)

## From a range to a position

![The engine fits a tag position from four ranges. FastAPI sends MQTT updates to the map and reads PostgreSQL history for replay.](docs/range-to-map.svg)

Imagine standing at T0. One distance tells you how far you are from A0, but leaves many possible positions. Each extra anchor adds another constraint. With the tag height fixed, the engine looks for the point on the floor plan whose predicted distances best match the measured ones.

1. **Measure.** The anchors connected to the network report their distances over MQTT, and the collector joins them into one timestamped round on `rtls/ranges`. A single anchor can also publish whole rounds over Wi-Fi or through the USB bridge.
2. **Locate.** The engine fits an X/Y position to the surveyed anchor coordinates at the configured tag height. A poor fit is rejected before the Kalman filter updates the track. The reported RMS residual tells you how well the ranges agree with the estimate. Use surveyed reference points to measure accuracy on the floor.
3. **Record and stream.** Accepted positions are stored in PostgreSQL and published over MQTT. FastAPI exposes the live stream over WebSocket and reads the database for route and heatmap queries.

## Run the simulator

Use Python 3.14.7 and Docker Compose. The simulator writes to the configured database, so use a test database for this walkthrough.

```sh
docker compose up -d
python -m venv .venv
```

Activate the environment in each terminal. On Windows x64, install the pinned dependencies with `python -m pip install -r requirements.lock.txt`. On Linux or macOS, use `python -m pip install -r requirements.txt`.

| Terminal | Command | What it does |
| --- | --- | --- |
| 1 | `python -m rtls.engine` | Listens for ranges and calculates positions |
| 2 | `python -m rtls.api` | Serves the local API and live stream |
| 3 | `python -m tools.simulator` | Moves a synthetic T0 through the anchor layout |

Open the [local API explorer](http://localhost:8000/docs). Check `GET /anchors` for A0 through A3 and `GET /tags` for T0.

| To inspect | Use |
| --- | --- |
| Live positions as they arrive | WebSocket `/ws/positions` |
| The recorded path of T0 | `GET /positions/T0` with `start` and `end` in UTC |
| Why the last round was accepted or rejected | `GET /diagnostics` or WebSocket `/ws/diagnostics` |
| Which component is down | `GET /health` |
| Sample counts per grid cell | `GET /heatmap` for the same period, optionally filtered by `tag_id` |

To practise an accuracy test without boards, keep the tag still and give one anchor a constant error:

```sh
python -m tools.simulator --still 3 2 --bias A1=0.4
```

Then open **Instalación**, **Precisión** in the floor plan and measure the point X 3, Y 2. The report marks these results as synthetic.

## Switch to hardware

The physical setup uses Makerfabs MaUWB boards. The anchors stay put and a tag travels with each object being tracked. Stop the simulator, measure your anchor coordinates and check T0 against known points. The [hardware and calibration guide](HARDWARE.md) covers network anchors, the USB gateway, MQTT messages and calibration.
