# RTLS backend

Anchor collector, serial gateway, MQTT positioning engine, PostgreSQL and FastAPI for a pharmacy UWB positioning system. The interface is a separate Git repository, `rtls-frontend`, usually cloned beside this one. Log and error messages are Spanish; keep the files in UTF-8.

## Commands

From this directory, with the interpreter of the project environment:

```powershell
.\.venv\Scripts\python.exe tests/run_all.py                 # everything, needs Docker
.\.venv\Scripts\python.exe -m unittest tests.test_solver    # one file
.\.venv\Scripts\python.exe -m unittest discover -s tests    # without Docker, skips the rest
.\.venv\Scripts\python.exe -m pip check
```

- `run_all.py` starts a disposable PostgreSQL and Mosquitto, runs every test file, and runs the engine, API, gateway and collector as real processes with a fake board, fake network anchors and network cuts. It fails if any test is skipped.
- If the interpreter or Docker does not start, report the check as blocked, not as a failure or a pass.
- Start the API with `python -m rtls.api`. Plain `uvicorn rtls.api:app` does not work on Windows.
- `tools/simulator.py` writes synthetic history to the configured database. Use a test database.

## Data flow

Network anchors → MQTT `rtls/reports/{anchor}` → `tools/collector.py`, or `tools/mauwb_gateway.py`, or the A0 Wi-Fi firmware → MQTT `rtls/ranges` → `rtls/engine.py` → PostgreSQL and MQTT `rtls/positions/{tag}` → `rtls/api.py` → REST and WebSocket. Run only one of the three publishers. `rtls/merging.py` holds the merge rules without network or clock.

## Database

- The engine runs `sql/schema.sql` at every start. It creates missing tables and never alters existing ones, and there is no migration runner. Changing an existing table or its data needs an explicit SQL migration.
- `sql/seed.sql` runs only on a new volume.
- `docker compose down -v` destroys the database. Do not use it as routine troubleshooting.
- `ranges` is the raw evidence and `positions` is derived from it. Do not silently remove data or replace rejected measurements with invented positions.
- One engine per database processes rounds, guarded by a PostgreSQL advisory lock. A stored round is not stored again. A crash can still lose a round.

## Contracts

- Coordinates and distances are metres. X is depth from the entrance, Y is width, Z is height.
- Surveyed anchor coordinates, tag height and zones live in PostgreSQL. Every calibration and zone change creates a version.
- `RTLS_TAG_HEIGHT` only seeds the first calibration.
- The gateway range scale defaults to `0.01` (centimetres to metres). Keep height, range tolerance and filter calibration adjustable. Hardware assumptions need measurements.
- Anchor reports carry `uptime_ms`, not a date, and may hold the whole round or only the distance of that anchor. The collector emits one round per tag and cycle, in measurement order, and never reopens a closed one.
- MQTT timestamps must carry a timezone. Reject invalid and non-finite values at input boundaries.
- A cycle yields at most one accepted position in the running engine. A rejected position must not change the filter state.
- RMS is a solver residual, not measured positional accuracy.
- Diagnostics (`cycles`, `rtls/diagnostics/{tag}`) and heartbeats (`rtls/health/{component}`) are separate from positions. A heartbeat older than 15 seconds is not current health.
- Replays read stored rounds. They must not publish or write positions.
- Configuration writes send `base_version` and get a 409 when it is outdated.

## Network and security

- The API answers only to a local `Host` and `Origin`, over REST and WebSocket (`rtls/local_only.py`). That is not authentication, and serving other computers means changing it on purpose.
- MQTT port 1883 is open to the local network without a password because the anchors publish to it.
- The project runs only on localhost, so authentication, TLS and other deployment work is deferred. Do not make it a requirement for local work, and do not broaden network access as part of a routine fix.
- When security work is requested, it must cover REST, WebSocket and MQTT, not just frontend controls or CORS.

## Code

- Read `README.md` and `HARDWARE.md` before changing startup, configuration or contracts.
- Trace every caller before changing a shared function, and fix the common point. Prefer existing helpers and dependencies to new abstractions.
- Organize by domain. Functions over 50 lines, files over 800 lines or more than four nesting levels are signs to review, not reasons to split a cohesive algorithm.
- Treat shared state and function inputs as immutable. Mutation is fine in components that own their state, such as filters and connections.
- Catch specific exceptions where you can recover, clean up or add context; otherwise let them propagate. Log useful context without credentials or location payloads, and not again at every layer.
- Validate API, MQTT, serial and configuration input: shape, type, finite numbers, ranges and timestamp order. Type annotations are not validation. Use schema validation for structured payloads; focused manual parsers are fine for hardware formats.
- Name fixed limits and units as constants. Do not remove calibration settings to simplify the code, and do not turn every literal into configuration.

## Tests and delivery

- For logic changes, add the smallest regression check that fails for the bug.
- Connection and recovery changes also need the disposable PostgreSQL and MQTT run of `run_all.py`.
- Hardware accuracy needs the actual boards and surveyed ground truth. Simulations cannot establish it.
- Update a README only when someone installing, configuring or using the project needs the information. Keep agent instructions and work summaries out of it.
- Report the checks you ran and what stays unverified. For an audit, report severity, trigger, evidence, impact and a next check, and do not turn it into remediation.
- Preserve unrelated changes, and commit or push only when the task authorizes it. Never commit `.env` files, credentials, virtual environments, build output or captures of employee locations.
