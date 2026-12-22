# Hardware and calibration

Use four fixed Makerfabs MaUWB ESP32S3 boards (A0 through A3) and one mobile tag (T0). These settings apply to the DW3000 model with AT firmware. Check the command set for your installed firmware before changing a board. [Makerfabs firmware and examples](https://github.com/Makerfabs/MaUWB_ESP32S3-with-STM32-AT-Command)

## Choose one publisher

- **Wi-Fi firmware.** The A0 sketch in the hardware workspace (`arduino/mauwb_a0`) sends ranges directly to MQTT after synchronizing its clock over NTP. Configure the local Wi-Fi network, broker and time server in that workspace. USB can supply power. Leave the Python serial gateway stopped.
- **USB bridge firmware.** Connect only A0 to the gateway computer. Its firmware must print `AT+RANGE` lines over USB at 115200 baud. Run `python tools/mauwb_gateway.py --port COM5 --mqtt-host localhost`, substituting the actual serial port and broker. Linux serial devices often look like `/dev/ttyACM0`. If the port cannot be opened at startup, the gateway exits and lists the available ports. If A0 is unplugged later, plug it back into the same USB socket and the gateway reopens the port by itself.

A1 through A3 and the mobile tag need power and a UWB radio link. Stop the simulator before publishing physical ranges under T0. The simulator loads anchor coordinates at startup, so restart it after changing the layout.

## Assign the roles

Configure one board at a time. For the documented AT firmware, send `AT?` and `AT+RESTORE`, then the row for that board:

| Board | Configuration |
| --- | --- |
| A0 | `AT+SETCFG=0,1,1,1` |
| A1 | `AT+SETCFG=1,1,1,1` |
| A2 | `AT+SETCFG=2,1,1,1` |
| A3 | `AT+SETCFG=3,1,1,1` |
| T0 | `AT+SETCFG=0,0,1,1` |

Send `AT+SETCAP=10,10,0`, `AT+SETRPT=1`, `AT+SAVE` and `AT+RESTART` to each board in order. Check for `OK` and confirm its role and ID after reboot. The example uses 6.8 Mbps with filtering enabled. Keep the radio settings consistent across the five boards.

## Survey the floor

Measure X, Y and Z in metres to the centre of each anchor antenna from a common origin. In the pharmacy layout, X runs from the front of the building towards the back and Y across its width. The solver estimates X and Y at one fixed tag height, so measure the height where T0 will travel too.

Enter the values in the floor plan, under **Instalación**, **Calibración**. The page lists what will change before you apply it, rejects anchors that are almost in a line, and keeps every version so you can restore an earlier one. The engine uses the new coordinates from the next measurement and starts tracking afresh. Existing routes retain the coordinates calculated at the time.

An anchor with stored measurements cannot be removed. Coordinates changed with SQL also work, and the engine records them as a new version.

The [second trial layout](sql/anchors_trial_2026_09_08_02.sql) and its [A1/A2 correction](sql/anchors_trial_2026_09_08_03.sql) document one installation.

## Update an existing database

The engine creates any missing tables when it starts, so start it before opening **Instalación**. Rounds recorded before this version have no diagnostics and cannot be used in accuracy tests.

New databases keep one finite position per tag and timestamp. A database created before this rule needs the migration once. Until then, the engine still works and only one instance processes rounds.

Stop the engine. From the backend folder, save a backup outside the repository and list what the migration would change:

```sh
docker compose exec postgres pg_dump -U rtls -d rtls -Fc -f /tmp/rtls.dump
docker compose cp postgres:/tmp/rtls.dump ../rtls-before-migration.dump
docker compose cp sql/. postgres:/tmp/rtls-sql
docker compose exec postgres psql -v ON_ERROR_STOP=1 -U rtls -d rtls -f /tmp/rtls-sql/check_positions.sql
```

The check changes nothing. It compares duplicate coordinates in metres and counts positions with NaN or infinite values. If the result looks right, run the migration:

```sh
docker compose exec postgres psql -v ON_ERROR_STOP=1 -U rtls -d rtls -f /tmp/rtls-sql/migrate_positions.sql
```

It keeps the first finite copy of each round and moves the others to `positions_archive`. Raw ranges stay as they are. If the check found non-finite positions, the API leaves them out and logs a warning each time. Run `archive_non_finite_positions.sql` the same way to move them to the archive. Both scripts can be repeated safely.

Run one engine per database. A second one waits, warns in its log and takes over if the first stops.

## Check a range round

The default input topic is `rtls/ranges`. Distances are metres and timestamps include a timezone. An example round:

```json
{
  "tag": "T0",
  "cycle": 182,
  "ts": "2026-08-17T10:30:00Z",
  "ranges": [
    {"anchor": "A0", "distance": 2.32, "rssi": -79.8},
    {"anchor": "A1", "distance": 4.01},
    {"anchor": "A2", "distance": 5.18},
    {"anchor": "A3", "distance": 6.33}
  ]
}
```

An accepted round publishes X, Y, timestamp, fit quality and anchor count to `rtls/positions/T0`. Put T0 at a known distance first. The USB gateway defaults to a scale of `0.01` for centimetres. If the firmware reports millimetres, use `--distance-scale 0.001`.

## Check accuracy on the floor

1. Open **Instalación**, **Precisión**. Place T0 on a point measured with a tape, enter its X, Y and antenna height, and record two minutes without moving it. Repeat for at least five points, including the centre and corners.
2. Read the median, 95th percentile and maximum error, and check **Mayor hueco**: the error only describes the time with positions. A large **Desplazamiento** points to wrong anchor coordinates, tag height or distance scale, or to an obstacle. **Dispersión** measures how much the position moves while the tag is still. A smoother filter reduces the second and does not correct the first.
3. Check coordinates, height and scale before tuning `ANTENNA_DELAY`, which is set in the firmware of each board. Editing coordinates does not calibrate the antennas.
4. Repeat with shelving or people between the tag and anchors. Keep these errors separate from the clear-line-of-sight results.
5. Under **Probar otros ajustes**, recalculate the same measurements with other filter settings or another calibration. The running engine does not change. To adopt a setting, restart the engine with the variable shown on the page, then confirm it with a new test.

The default solver needs at least three anchors that are not close to a straight line. With anchors at 0, 3 and 6 m and the middle one only 0.1 m off the line, the mirrored point fits the ranges equally well, so the engine stores the ranges without a position. The check applies to the anchors present in each round. The `quality` field is the root mean square residual in metres before smoothing. It measures how well the ranges agree with the fitted position. Compare with a surveyed point to measure actual position error.

## Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `RTLS_MIN_ANCHORS` | `3` | Set to 4 to require all four anchors |
| `RTLS_TAG_HEIGHT` | `1.0` m | Tag height for the first calibration. After that, change it under **Instalación**, **Calibración** |
| `RTLS_RANGE_HEIGHT_TOLERANCE` | `0.1` m | Noise allowance near the vertical separation |
| `RTLS_RANGE_WINDOW_S` | `2.0` s | Group single-range messages into one position. A cycle number repeated within this time counts as a retransmission |
| `RTLS_MAX_FUTURE_S` | `2.0` s | Reject a measurement dated further ahead of the engine clock. Smaller leads are stored at receipt time and `raw` keeps the original date |
| `RTLS_MAX_RMS` | `1.0` m | Reject a fit above this residual |
| `RTLS_MIN_ANCHOR_SPREAD` | `0.08` | Reject anchors too close to a straight line: spread across the line divided by spread along it |
| `RTLS_KF_PROCESS_NOISE` | `0.5` m/s^1.5 | Expected changes of velocity. Raise it to follow turns faster, lower it to smooth a still tag more. The response to turns and stops stays nearly the same from 1 to 10 Hz |
| `RTLS_KF_MEAS_NOISE` | `0.3` m | Expected error of each solved position |
| `RTLS_MAX_INNOVATION` | `4` | Reject a position this many standard deviations away from the predicted one. Lower it to reject more bad ranges, at the cost of losing rounds during sharp turns |
| `RTLS_TRACK_TIMEOUT_S` | `1.5` s | Time without an accepted position after which tracking accepts the next one. Keep it between one and two round intervals at 1 Hz |

The tracking defaults come from simulation with 0.1 m of range noise. Confirm them with surveyed points before relying on them. A bias that is present from the first round, or that lasts longer than `RTLS_TRACK_TIMEOUT_S`, still moves the position. At 1 Hz, a single 2 m range error often looks like normal walking and is accepted too.

Broker, topic and database settings are listed in [the configuration module](rtls/config.py). The Compose broker uses anonymous access for local development. MQTT runs at QoS 0, so measurements lost during a disconnection leave gaps in history. The USB gateway logs how many rounds it could not send. Treat that count as a minimum: rounds sent in the last seconds before the broker stops answering can be lost without notice.
