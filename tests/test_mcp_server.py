"""
Tests for the MCP server layer (mcp_server.py).

Unlike test_web_gui.py (which uses app.test_client()), these tests exercise
the real transports the MCP tools use: actual HTTP against a live Flask
server and actual Modbus TCP against a live pymodbus server, both started
on test ports. CONFIG in mcp_server is monkeypatched to point at them.

These tests do NOT test the MCP protocol itself (stdio/JSON-RPC) — they
call the tool functions directly, which the MCPServer.tool() decorator
leaves unchanged.
"""
import json
import threading
import time

import pytest

from mcp_server import (
    CONFIG, simulator_status, set_params, inject_fault_errors,
    set_cycle_duration, read_registers, read_measurement, write_registers,
    send_command, get_register_map,
)
from instrument_sim import REG_ERROR1, REG_STATUS, REG_SPAN_VALUE, STATUS_STANDBY

FLASK_TEST_PORT = 15180  # away from the 15020+ modbus test-port range


@pytest.fixture
def mcp_env(sim_with_server, monkeypatch):
    """One sim + live Modbus server (via sim_with_server) + a live Flask
    server on FLASK_TEST_PORT; CONFIG pointed at both."""
    from werkzeug.serving import make_server
    from web_gui import app as flask_app, set_instruments, set_active_count

    sim = sim_with_server
    set_instruments([sim])
    set_active_count(1)

    server = make_server('127.0.0.1', FLASK_TEST_PORT, flask_app,
                         threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)

    monkeypatch.setattr(CONFIG, 'web_url', f'http://127.0.0.1:{FLASK_TEST_PORT}')
    monkeypatch.setattr(CONFIG, 'base_port', sim.port)
    monkeypatch.setattr(CONFIG, 'modbus_host', '127.0.0.1')

    yield sim

    server.shutdown()
    thread.join(timeout=5)
    sim.force_standby()


class TestControlPlane:
    """Tools backed by the web console REST API (real HTTP)."""

    def test_simulator_status(self, mcp_env):
        result = simulator_status()
        assert result["active_count"] == 1
        assert len(result["instruments"]) == 1
        assert result["instruments"][0]["number"] == 1
        assert result["instruments"][0]["status"] == STATUS_STANDBY

    def test_set_params(self, mcp_env):
        result = set_params(1, {"D01": 1.5, "I03": 250.0})
        assert result["ok"] is True
        assert mcp_env.D01 == 1.5
        assert mcp_env.I03 == 250.0

    def test_inject_fault_errors(self, mcp_env):
        result = inject_fault_errors(1, error1=1)
        assert result["ok"] is True
        assert mcp_env.registers[REG_ERROR1] == 1
        # Visible through the Modbus data plane too
        rr = read_registers(1, REG_ERROR1, 1)
        assert rr["registers"] == [1]

    def test_set_cycle_duration(self, mcp_env):
        result = set_cycle_duration(1, 42)
        assert result["ok"] is True
        assert mcp_env.cycle_duration == 42


class TestDataPlane:
    """Tools doing raw Modbus TCP against the simulated device."""

    def test_read_registers_raw(self, mcp_env):
        rr = read_registers(1, REG_STATUS, 1)
        assert rr["registers"] == [STATUS_STANDBY]
        assert rr["instrument"] == 1
        assert rr["address"] == REG_STATUS

    def test_read_registers_float_decode(self, mcp_env):
        # span_value defaults to 10.0 on a fresh sim
        rr = read_registers(1, REG_SPAN_VALUE, 2, "float")
        assert rr["floats"] == [pytest.approx(10.0)]

    def test_write_read_roundtrip(self, mcp_env):
        # 10.25 as big-endian float pair
        result = write_registers(1, REG_SPAN_VALUE, [0x4124, 0x0000])
        assert result["ok"] is True
        rr = read_registers(1, REG_SPAN_VALUE, 2, "float")
        assert rr["floats"] == [pytest.approx(10.25)]
        assert mcp_env.read_float(REG_SPAN_VALUE) == pytest.approx(10.25)

    def test_read_measurement_named_decode(self, mcp_env):
        result = read_measurement(1)
        v = result["values"]
        assert result["unit_id"] == 11
        assert v["status"] == STATUS_STANDBY
        assert v["status_name"] == "Standby"
        assert v["zero_coef"] == pytest.approx(1.0)
        assert v["span_value"] == pytest.approx(10.0)

    def test_send_command_triggers_cycle(self, mcp_env):
        """send_command("blank") -> status register becomes 2 (Blank Measurement)."""
        result = send_command(1, "blank")
        assert result["ok"] is True
        assert result["command"] == "blank"
        assert result["register"] == 402
        # Give the cycle thread a moment to set the status register
        for _ in range(20):
            rr = read_registers(1, REG_STATUS, 1)
            if rr["registers"][0] == 2:
                break
            time.sleep(0.1)
        assert rr["registers"][0] == 2
        mcp_env.force_standby()

    def test_send_command_calibration(self, mcp_env):
        result = send_command(1, "zero_calibration")
        assert result["ok"] is True
        assert result["register"] == 400
        mcp_env.force_standby()


class TestReference:
    def test_get_register_map(self):
        rm = get_register_map()
        assert rm["unit_id"] == 11
        assert rm["datastore_size"] == 440
        names = {r["name"] for r in rm["registers"]}
        assert {"concentration", "status", "measure_cmd"} <= names
        by_name = {r["name"]: r for r in rm["registers"]}
        assert by_name["concentration"]["address"] == 100
        assert by_name["concentration"]["type"] == "float"


class TestErrorPaths:
    def test_bad_decode_option(self, mcp_env):
        assert "error" in read_registers(1, 0, 1, "bcd")

    def test_address_out_of_range(self, mcp_env):
        assert "error" in write_registers(1, 439, [1, 2])

    def test_bad_values(self, mcp_env):
        assert "error" in write_registers(1, 100, [70000])

    def test_unknown_command(self, mcp_env):
        assert "error" in send_command(1, "warp")

    def test_reserved_sample_mode(self, mcp_env):
        assert "error" in send_command(1, "sample")

    def test_invalid_instrument_number(self, mcp_env):
        assert "error" in read_registers(9, 0, 1)
