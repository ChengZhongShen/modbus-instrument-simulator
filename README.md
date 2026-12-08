# Modbus Instrument Simulator

A multi-instrument **Modbus TCP device simulator** with a web control console and
log replay. It simulates up to 5 generic multi-parameter measurement instruments
(1 Modbus TCP server per instrument) so you can develop and test SCADA / host
software **without any hardware**.

Features:

- 1-5 simulated instruments, each on its own Modbus TCP port (502, 503, ... 506), unit ID 11
- Realistic measurement cycle state machine (standby → measuring → standby) running in background threads
- Fault injection: timeout (writes are silently dropped), out-of-spec "fail next" data, error registers
- **Replay mode**: replay a previously recorded log file (with time compression) so host
  software sees the exact sequence of measurements and errors from a real run
- Flask web dashboard for controlling parameters, errors, cycle duration and replay

## Architecture

```
                +---------------------+
                |       app.py        |   entry point (argparse)
                +---------------------+
                  |                 |
     +------------+                 +-------------+
     |                                            |
     v                                            v
+---------------------+                +----------------------+
|  N x InstrumentSim  |                |   web_gui.py (Flask) |
|  (state machine +   |                |   REST API + SPA     |
|   register store)   |                |   http://localhost:5001
+---------------------+                +----------------------+
     |                                            |
     v                                            |
+------------------------------+                  |
| modbus_server.py (pymodbus   |                  |
| 2.x sync TCP server)         |                  |
| instrument #1 -> port 502    |                  |
| instrument #2 -> port 503    |                  |
| ...                          |                  |
| instrument #5 -> port 506    |                  |
+------------------------------+                  |
     ^                                            |
     |        SCADA / host software               |
     +------- (Modbus TCP client)                 |
                                                  |
        log_parser.py + replay_engine.py <--------+
        (parse log files -> replay events)
```

## Quick start

```bash
pip install -r requirements.txt
python app.py            # 3 instruments (default), web console on port 5001
```

Then open <http://localhost:5001>.

Command line options:

```
python app.py 5                    # 5 instruments
python app.py 1 --replay examples/logs/unit1-20260101.txt --replay-speed 1000
```

- `count` — number of instruments (1-5, default 3)
- `--replay FILE` — auto-load a log file for replay on instrument 1
- `--replay-session N` — which session in the log to replay (default 0)
- `--replay-speed N` — time compression factor (default 1000)

## Register map

All values are holding registers, 0-based addressing, Modbus unit ID 11.
32-bit floats are big-endian word pairs (`[hi, lo]`).

| Address | Size | Name | Type | Description |
|--------:|-----:|------|------|-------------|
| 100 | 2 | CONCENTRATION | float | Measurement value (mg/L), updated live during a cycle |
| 200 | 1 | STATUS | int | Device state: 0 = standby, 2 = blank measurement, 3 = standard measurement, 4 = zero calibration, 5 = span calibration |
| 202 | 1 | ERROR1 | int | Error flags (bit 0 = serious fault) |
| 203 | 1 | ERROR2 | int | Minor fault 1 |
| 204 | 1 | ERROR3 | int | Minor fault 2 |
| 300 | 2 | LEVEL_A | float | Process value A (e.g. sample volume per cycle) |
| 302 | 2 | LEVEL_B | float | Process value B |
| 304 | 2 | RATE | float | Rate value |
| 306 | 2 | INDEX_A | float | Index value A |
| 308 | 2 | INDEX_B | float | Index value B |
| 310 | 2 | TOTAL_A | float | Total value A |
| 312 | 2 | TOTAL_B | float | Total value B |
| 400 | 1 | CALIB_CMD | int (WO) | Write 1 = zero calibration, 2 = span calibration |
| 402 | 1 | MEASURE_CMD | int (WO) | Write mode 1-7: 1 sample (reserved), 2 blank, 3 standard, 4 check-low, 5 trace, 6 check-high, 7 verify |
| 404 | 2 | ZERO_CAL_TIMES | float | Calibration config |
| 406 | 2 | ZERO_CAL_DEL_TIMES | float | Calibration config |
| 408 | 2 | SPAN_CAL_TIMES | float | Calibration config |
| 410 | 2 | SPAN_CAL_DEL_TIMES | float | Calibration config |
| 412 | 2 | ZERO_COEF | float | Zero coefficient |
| 414 | 2 | SPAN_VALUE | float | Span standard value (default 10.0) |
| 416 | 2 | SPAN_COEF | float | Span coefficient |
| 418 | 2 | EXTERNAL_START | float | External start config |

The datastore covers addresses 0-439 (`DATASTORE_SIZE = 440`); writes outside
this range are rejected by the Modbus server.

## Web dashboard REST API

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/status` | JSON status of all active instruments |
| POST | `/api/count` | `{"count": 3}` — change active instrument count (1-5) |
| POST | `/api/instrument/<n>/params` | `{"D01": 0.0, "D02": 0.0, "I01".."I07": ...}` — set data-generation parameters |
| POST | `/api/instrument/<n>/errors` | `{"error1": 1, "error2": 0, "error3": 0}` — set error registers |
| POST | `/api/instrument/<n>/timeout` | `{"enabled": true}` — drop all Modbus writes (client sees timeouts) |
| POST | `/api/instrument/<n>/duration` | `{"duration": 60}` — set cycle duration in seconds (10-600) |
| POST | `/api/instrument/<n>/force_standby` | Emergency reset to standby |
| POST | `/api/instrument/<n>/fail` | Make the current cycle produce out-of-spec data |
| POST | `/api/replay/load` | `{"file_path": "...", "instrument": 1}` — parse a log file (must be under `examples/logs`) |
| POST | `/api/replay/start/<n>` | `{"session": 0, "time_compression": 1000}` — start replay mode |
| POST | `/api/replay/stop/<n>` | Stop replay mode |
| GET | `/api/replay/status` | Replay progress per instrument |
| GET | `/api/browse?path=...` | List directories/files (restricted to `examples/logs` subtree) |
| GET | `/api/browse/paths` | Quick-access paths for the file browser |

## Replay log format

Replay logs are plain text with one event per measurement cycle:

```
2026-01-01 09:55:00,010 The protocal config:
'SerialNo': 'unit1'
'MeasureRange': 100
2026-01-01 10:00:00,000 Starting CalA 1
2026-01-01 10:03:12,340 test_data:
     CONC  LEVEL_A  LEVEL_B    RATE  INDEX_A  INDEX_B  TOTAL_A  TOTAL_B
     0.02  0.1001     300     201      101   0.1001   0.2002     300
2026-01-01 10:19:00,000 Starting ModeD 1
2026-01-01 10:22:44,019 Instrument HardWare error
2026-01-01 10:37:00,000 The Protocol Stopped
```

- Timestamp format: `YYYY-MM-DD HH:MM:SS,mmm`
- `Starting <TaskName> <repetition>` begins a cycle; it ends with a
  `test_data:` block (header + 8 space-separated values: concentration,
  level_a, level_b, rate, index_a, index_b, total_a, total_b), an
  `Instrument HardWare error` line, or an `Instrument Status Error` line
- `The Protocol Stopped` delimits sessions within one file
- Valid task names: `ModeA`-`ModeG`, `CalA`, `CalB`

Synthetic example logs are provided in `examples/logs/` (`unit1-20260101.txt`,
`unit2-20260102.txt`). The file browser and `/api/replay/load` endpoint are
restricted to this directory.

## Testing

```bash
pip install pytest
pytest tests/ -v            # full suite (includes ~12 slow tests, several minutes)
pytest tests/ -v -m "not slow"   # fast subset only
```

## Known limitations

- **pymodbus 2.x only.** The server uses `pymodbus.server.sync` /
  `ModbusSlaveContext(zero_mode=True)`, APIs that were removed in pymodbus 3.x.
  `requirements.txt` pins `pymodbus==2.2.0`. Note that pymodbus 2.2.0 predates
  Python 3.13 and may not install/import on the newest interpreters; use
  Python 3.8-3.11 if you hit installation issues.
- The web file browser (`/api/browse`) can only list the `examples/logs`
  directory and its subtree; `/api/replay/load` enforces the same restriction.
- The Flask dev server and Modbus servers bind to `0.0.0.0` — intended for
  testing only, not for production exposure.
- Only holding registers (FC3/FC4 read, FC6/FC16 write) are simulated; the
  sample-measurement mode (mode 1) is reserved and not implemented.

## License

MIT — see [LICENSE](LICENSE).
