"""
MCP server for the Modbus Instrument Simulator.

Lets AI agents (and humans) drive a running simulator instance over two planes:

- Data plane: raw Modbus TCP reads/writes against the virtual devices
  (ports 502-506, unit ID 11) — the exact same network path a real host
  application or Python driver would use. Includes float decoding helpers
  for the 32-bit big-endian register pairs.
- Control plane: HTTP calls to the web console REST API — parameters,
  fault injection (error registers / timeout simulation / fail-next),
  cycle duration, and log replay.

PREREQUISITE: the simulator must already be running:
    python app.py            # 3 instruments, web console on http://localhost:5001

Configuration (env vars, all optional):
    SIM_WEB_URL       base URL of the web console   (default http://localhost:5001)
    SIM_MODBUS_HOST   Modbus TCP host               (default localhost)
    SIM_BASE_PORT     Modbus TCP port of instrument 1 (default 502; instrument N = base + N - 1)
    SIM_MODBUS_UNIT   Modbus unit ID                (default 11)

Run standalone (stdio transport):
    python mcp_server.py

Register with Claude Code (project scope):
    claude mcp add modbus-simulator -- python path/to/mcp_server.py
"""
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Optional

# Add project directory to path for imports (same pattern as app.py)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.mcpserver import MCPServer

from instrument_sim import (
    registers_to_float,
    REG_CONCENTRATION, REG_STATUS, REG_ERROR1, REG_ERROR2, REG_ERROR3,
    REG_LEVEL_A, REG_LEVEL_B, REG_RATE, REG_INDEX_A, REG_INDEX_B,
    REG_TOTAL_A, REG_TOTAL_B, REG_CALIB_CMD, REG_MEASURE_CMD,
    REG_ZERO_CAL_TIMES, REG_ZERO_CAL_DEL_TIMES, REG_SPAN_CAL_TIMES,
    REG_SPAN_CAL_DEL_TIMES, REG_ZERO_COEF, REG_SPAN_VALUE, REG_SPAN_COEF,
    REG_EXTERNAL_START, DATASTORE_SIZE,
)

mcp = MCPServer("modbus-instrument-simulator")


# ---------------------------------------------------------------------------
# Configuration (module-level so tests can monkeypatch it)
# ---------------------------------------------------------------------------

class Config:
    web_url = os.environ.get("SIM_WEB_URL", "http://localhost:5001")
    modbus_host = os.environ.get("SIM_MODBUS_HOST", "localhost")
    base_port = int(os.environ.get("SIM_BASE_PORT", "502"))
    unit_id = int(os.environ.get("SIM_MODBUS_UNIT", "11"))


CONFIG = Config()

MAX_INSTRUMENTS = 5
REST_TIMEOUT_SEC = 10
MODBUS_TIMEOUT_SEC = 10

STATUS_NAMES = {
    0: "Standby",
    2: "Blank Measurement",
    3: "Standard Measurement",
    4: "Zero Calibration",
    5: "Span Calibration",
}

# Named register map: name -> (address, kind) where kind is "float" (2 regs) or "int" (1 reg)
NAMED_REGISTERS = {
    "concentration":   (REG_CONCENTRATION, "float"),
    "status":          (REG_STATUS, "int"),
    "error1":          (REG_ERROR1, "int"),
    "error2":          (REG_ERROR2, "int"),
    "error3":          (REG_ERROR3, "int"),
    "level_a":         (REG_LEVEL_A, "float"),
    "level_b":         (REG_LEVEL_B, "float"),
    "rate":            (REG_RATE, "float"),
    "index_a":         (REG_INDEX_A, "float"),
    "index_b":         (REG_INDEX_B, "float"),
    "total_a":         (REG_TOTAL_A, "float"),
    "total_b":         (REG_TOTAL_B, "float"),
    "calib_cmd":       (REG_CALIB_CMD, "int"),
    "measure_cmd":     (REG_MEASURE_CMD, "int"),
    "zero_cal_times":  (REG_ZERO_CAL_TIMES, "float"),
    "zero_cal_del_times": (REG_ZERO_CAL_DEL_TIMES, "float"),
    "span_cal_times":  (REG_SPAN_CAL_TIMES, "float"),
    "span_cal_del_times": (REG_SPAN_CAL_DEL_TIMES, "float"),
    "zero_coef":       (REG_ZERO_COEF, "float"),
    "span_value":      (REG_SPAN_VALUE, "float"),
    "span_coef":       (REG_SPAN_COEF, "float"),
    "external_start":  (REG_EXTERNAL_START, "float"),
}

REGISTER_MAP_DOC = [
    # (name, address, size_regs, type, access, description)
    ("concentration", 100, 2, "float", "R", "Primary measurement value (mg/L), updates live during a cycle"),
    ("status", 200, 1, "int", "R", "0=standby, 2=blank, 3=standard/check/trace/verify, 4=zero cal, 5=span cal"),
    ("error1", 202, 1, "int", "R", "Error flags, bit 0 = serious fault"),
    ("error2", 203, 1, "int", "R", "Minor fault 1"),
    ("error3", 204, 1, "int", "R", "Minor fault 2"),
    ("level_a", 300, 2, "float", "R", "Process value A (e.g. sample volume per cycle)"),
    ("level_b", 302, 2, "float", "R", "Process value B"),
    ("rate", 304, 2, "float", "R", "Rate value"),
    ("index_a", 306, 2, "float", "R", "Index value A"),
    ("index_b", 308, 2, "float", "R", "Index value B"),
    ("total_a", 310, 2, "float", "R", "Total value A"),
    ("total_b", 312, 2, "float", "R", "Total value B"),
    ("calib_cmd", 400, 1, "int", "WO", "Write 1 = zero calibration, 2 = span calibration"),
    ("measure_cmd", 402, 1, "int", "WO", "Write 2=blank, 3=standard, 4=check-low, 5=trace, 6=check-high, 7=verify (mode 1 reserved)"),
    ("zero_cal_times", 404, 2, "float", "RW", "Calibration config"),
    ("zero_cal_del_times", 406, 2, "float", "RW", "Calibration config"),
    ("span_cal_times", 408, 2, "float", "RW", "Calibration config"),
    ("span_cal_del_times", 410, 2, "float", "RW", "Calibration config"),
    ("zero_coef", 412, 2, "float", "RW", "Zero coefficient"),
    ("span_value", 414, 2, "float", "RW", "Span standard value (default 10.0)"),
    ("span_coef", 416, 2, "float", "RW", "Span coefficient"),
    ("external_start", 418, 2, "float", "RW", "External start config"),
]

MEASURE_MODES = {
    "blank": 2, "standard": 3, "check_low": 4,
    "trace": 5, "check_high": 6, "verify": 7,
}
CALIB_MODES = {"zero": 1, "zero_calibration": 1, "span": 2,
               "span_calibration": 2}


# ---------------------------------------------------------------------------
# Transport helpers
# ---------------------------------------------------------------------------

def _rest(method, path, body=None):
    """Call the web console REST API. Returns (status_code, parsed_json_or_text)."""
    url = CONFIG.web_url.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=REST_TIMEOUT_SEC) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw or str(e)}
    except urllib.error.URLError as e:
        return None, {"error": f"Simulator web console unreachable at {url}: {e.reason}. "
                               f"Start it first: python app.py"}


def _modbus(instrument, fn):
    """Open a Modbus TCP client to the given instrument and run fn(client)."""
    if not 1 <= instrument <= MAX_INSTRUMENTS:
        return {"error": f"Invalid instrument number {instrument} (1-{MAX_INSTRUMENTS})"}
    from pymodbus.client.sync import ModbusTcpClient
    client = ModbusTcpClient(CONFIG.modbus_host,
                             port=CONFIG.base_port + instrument - 1,
                             timeout=MODBUS_TIMEOUT_SEC)
    try:
        if not client.connect():
            return {"error": f"Cannot connect to Modbus TCP {CONFIG.modbus_host}:"
                             f"{CONFIG.base_port + instrument - 1}. Is the simulator running?"}
        return fn(client)
    finally:
        client.close()


def _decode_floats(regs):
    """Decode a register list into 32-bit big-endian floats, 2 registers each."""
    if len(regs) % 2:
        return None, f"Register count {len(regs)} is odd; floats need pairs"
    return [registers_to_float(regs[i], regs[i + 1]) for i in range(0, len(regs), 2)], None


# ---------------------------------------------------------------------------
# Control-plane tools (web console REST API)
# ---------------------------------------------------------------------------

@mcp.tool()
def simulator_status() -> dict:
    """Get the status of all active simulated instruments: state, current
    concentration, error registers, cycle progress, parameters, replay state.
    Start here to see what is running."""
    status, body = _rest("GET", "/api/status")
    return body


@mcp.tool()
def set_active_count(count: int) -> dict:
    """Change how many instruments are active (1-5). Instrument N listens on
    Modbus TCP port 502+N-1."""
    status, body = _rest("POST", "/api/count", {"count": count})
    return body


@mcp.tool()
def set_params(instrument: int, params: dict) -> dict:
    """Set data-generation parameters for one instrument.

    Keys (all floats, any subset): D01 (concentration offset), D02 (concentration
    drift per minute), I01 (level_a offset), I02 (level_b base), I03 (rate base),
    I04 (index_a base), I05 (index_b base), I06 (total_a base), I07 (total_b base).
    Example: {"D01": 1.5, "I03": 250.0}"""
    status, body = _rest("POST", f"/api/instrument/{instrument}/params", params)
    return body


@mcp.tool()
def inject_fault_errors(instrument: int, error1: Optional[int] = None,
                        error2: Optional[int] = None,
                        error3: Optional[int] = None) -> dict:
    """Fault injection: write the device's error registers directly (bit 0 of
    error1 = serious fault). A host driver should detect these. Pass null to
    leave a register unchanged."""
    payload = {k: v for k, v in
               {"error1": error1, "error2": error2, "error3": error3}.items()
               if v is not None}
    status, body = _rest("POST", f"/api/instrument/{instrument}/errors", payload)
    return body


@mcp.tool()
def simulate_timeout(instrument: int, enabled: bool) -> dict:
    """Fault injection: make the instrument silently drop ALL Modbus writes,
    so a host client sees request timeouts. Great for testing driver retry
    logic and error handling."""
    status, body = _rest("POST", f"/api/instrument/{instrument}/timeout",
                         {"enabled": enabled})
    return body


@mcp.tool()
def trigger_fail(instrument: int) -> dict:
    """Fault injection: make the cycle currently running on this instrument
    finish with out-of-spec data (concentration +100, rate/index pinned to
    9999). Only works while a cycle is running, not in Standby."""
    status, body = _rest("POST", f"/api/instrument/{instrument}/fail")
    return body


@mcp.tool()
def set_cycle_duration(instrument: int, seconds: int) -> dict:
    """Set the measurement cycle duration in seconds (10-600, default 180).
    Lower values make cycles finish faster during testing."""
    status, body = _rest("POST", f"/api/instrument/{instrument}/duration",
                         {"duration": seconds})
    return body


@mcp.tool()
def force_standby(instrument: int) -> dict:
    """Emergency reset an instrument to Standby (cancels the running cycle)."""
    status, body = _rest("POST", f"/api/instrument/{instrument}/force_standby")
    return body


# ---------------------------------------------------------------------------
# Replay tools
# ---------------------------------------------------------------------------

@mcp.tool()
def list_replay_logs(path: str = "") -> dict:
    """List available replay log files under examples/logs. Returns dirs and
    files with full paths — feed a file path into load_replay_log."""
    query = f"?path={urllib.request.quote(path)}" if path else ""
    status, body = _rest("GET", "/api/browse" + query)
    return body


@mcp.tool()
def load_replay_log(instrument: int, file_path: str) -> dict:
    """Parse a recorded log file for replay on one instrument. The path must be
    inside the simulator's examples/logs directory (browse with
    list_replay_logs first). Returns the sessions found in the file."""
    status, body = _rest("POST", "/api/replay/load",
                         {"file_path": file_path, "instrument": instrument})
    return body


@mcp.tool()
def start_replay(instrument: int, session: int = 0,
                 time_compression: int = 1000) -> dict:
    """Start replay mode: the instrument replays the exact measurement/error
    sequence from a loaded log, time-compressed. Each write to the measure_cmd
    register consumes the next replayed event."""
    status, body = _rest("POST", f"/api/replay/start/{instrument}",
                         {"session": session, "time_compression": time_compression})
    return body


@mcp.tool()
def stop_replay(instrument: int) -> dict:
    """Stop replay mode; the instrument returns to generating synthetic data."""
    status, body = _rest("POST", f"/api/replay/stop/{instrument}")
    return body


@mcp.tool()
def replay_status() -> dict:
    """Replay progress per instrument: active, loaded, current event."""
    status, body = _rest("GET", "/api/replay/status")
    return body


# ---------------------------------------------------------------------------
# Data-plane tools (raw Modbus TCP — same path a real host/driver uses)
# ---------------------------------------------------------------------------

@mcp.tool()
def read_registers(instrument: int, address: int, count: int = 1,
                   decode: str = "raw") -> dict:
    """Read holding registers from a virtual instrument over Modbus TCP
    (function code 3). instrument is 1-5 (port 502+N-1, unit ID 11).

    decode: "raw" returns 16-bit ints; "float" groups registers into pairs and
    decodes 32-bit big-endian floats ([hi, lo] word order)."""
    if decode not in ("raw", "float"):
        return {"error": 'decode must be "raw" or "float"'}

    def do(client):
        rr = client.read_holding_registers(address, count, unit=CONFIG.unit_id)
        if rr.isError():
            return {"error": f"Modbus error: {rr}"}
        regs = list(rr.registers)
        result = {"instrument": instrument, "address": address, "count": count,
                  "registers": regs}
        if decode == "float":
            values, err = _decode_floats(regs)
            if err:
                return {"error": err}
            result["floats"] = values
        return result

    return _modbus(instrument, do)


@mcp.tool()
def read_measurement(instrument: int) -> dict:
    """Read all named registers of a virtual instrument over Modbus TCP and
    decode them into a friendly dict: concentration, status (with name),
    error1-3, level_a/b, rate, index_a/b, total_a/b, calibration config.
    This is the 'driver-level' view of the device."""
    def do(client):
        out = {}
        errors = []
        for name, (addr, kind) in NAMED_REGISTERS.items():
            count = 2 if kind == "float" else 1
            rr = client.read_holding_registers(addr, count, unit=CONFIG.unit_id)
            if rr.isError():
                errors.append(f"{name}@{addr}: {rr}")
                continue
            regs = list(rr.registers)
            if kind == "float":
                out[name] = round(registers_to_float(regs[0], regs[1]), 6)
            else:
                out[name] = regs[0]
        if "status" in out:
            out["status_name"] = STATUS_NAMES.get(out["status"], "Unknown")
        result = {"instrument": instrument,
                  "modbus": f"{CONFIG.modbus_host}:{CONFIG.base_port + instrument - 1}",
                  "unit_id": CONFIG.unit_id,
                  "values": out}
        if errors:
            result["errors"] = errors
        return result

    return _modbus(instrument, do)


@mcp.tool()
def write_registers(instrument: int, address: int, values: list) -> dict:
    """Write holding registers over Modbus TCP (function code 16). Writes go
    through the full Modbus server path and trigger the instrument state
    machine when they hit command registers (400/402). Address range 0-439."""
    if not values or any(not isinstance(v, int) or not 0 <= v <= 0xFFFF
                         for v in values):
        return {"error": "values must be a non-empty list of ints 0-65535"}
    if address < 0 or address + len(values) > DATASTORE_SIZE:
        return {"error": f"Address range 0-{DATASTORE_SIZE - 1} exceeded"}

    def do(client):
        rq = client.write_registers(address, values, unit=CONFIG.unit_id)
        if rq.isError():
            return {"error": f"Modbus error: {rq}"}
        return {"instrument": instrument, "address": address,
                "written": len(values), "ok": True}

    return _modbus(instrument, do)


@mcp.tool()
def send_command(instrument: int, command: str) -> dict:
    """Send a calibration or measurement command to the instrument over Modbus
    (the friendly wrapper around writing registers 400/402). Starts a cycle in
    a background thread; watch it with simulator_status or read_measurement.

    Calibration (register 400): "zero_calibration" (or "zero"),
    "span_calibration" (or "span"). Measurement (register 402): "blank",
    "standard", "check_low", "trace", "check_high", "verify"."""
    command = command.strip().lower()
    if command == "sample":
        return {"error": "sample (mode 1) is reserved and not implemented"}
    if command in CALIB_MODES:
        addr, value = REG_CALIB_CMD, CALIB_MODES[command]
    elif command in MEASURE_MODES:
        addr, value = REG_MEASURE_CMD, MEASURE_MODES[command]
    else:
        return {"error": f"Unknown command '{command}'. Calibration: "
                         f"{sorted(CALIB_MODES)}. Measurement: {sorted(MEASURE_MODES)}"}
    return {**write_registers(instrument, addr, [value]),
            "command": command, "register": addr}


@mcp.tool()
def get_register_map() -> dict:
    """Reference: full register map of the simulated instruments — names,
    addresses (0-based holding registers), sizes, types, access, descriptions.
    32-bit floats are big-endian register pairs. Use it to plan reads/writes."""
    return {
        "unit_id": CONFIG.unit_id,
        "addressing": "0-based holding registers",
        "float_encoding": "32-bit big-endian, [hi, lo] word order",
        "datastore_size": DATASTORE_SIZE,
        "registers": [
            {"name": n, "address": a, "size": s, "type": t, "access": acc,
             "description": d}
            for (n, a, s, t, acc, d) in REGISTER_MAP_DOC
        ],
    }


if __name__ == "__main__":
    mcp.run()
