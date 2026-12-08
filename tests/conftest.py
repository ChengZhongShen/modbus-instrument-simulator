"""
Shared pytest fixtures for the Modbus instrument simulator tests.

Test ports use the 15020+ range to avoid conflicts with the default
simulator ports (502-506). Cycle duration is overridden to 10s for fast
test execution.
"""
import os
import sys
import time
import threading
import pytest

# Add project directory to path for imports
sim_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sim_dir not in sys.path:
    sys.path.insert(0, sim_dir)

from instrument_sim import InstrumentSim, REG_SPAN_VALUE, REG_ZERO_COEF, REG_SPAN_COEF
from modbus_server import create_modbus_server

# Port allocator to avoid conflicts between parallel tests
_port_counter = 15020
_port_lock = threading.Lock()


def _next_port():
    global _port_counter
    with _port_lock:
        port = _port_counter
        _port_counter += 1
    return port


@pytest.fixture
def sim():
    """Create an InstrumentSim with cycle_duration=10 for fast tests."""
    s = InstrumentSim(number=1, port=_next_port())
    s.cycle_duration = 10
    return s


@pytest.fixture
def sim_with_server(sim):
    """Create an InstrumentSim and start a Modbus TCP server for it."""
    thread = create_modbus_server(sim, sim.port)
    time.sleep(0.3)  # Wait for server to start accepting connections
    yield sim
    # Server runs in daemon thread, will be cleaned up on exit


@pytest.fixture
def modbus_client(sim_with_server):
    """Create a raw pymodbus client connected to the test server."""
    from pymodbus.client.sync import ModbusTcpClient
    client = ModbusTcpClient('127.0.0.1', port=sim_with_server.port, timeout=2)
    client.connect()
    yield client
    client.close()


@pytest.fixture
def flask_client():
    """Create a Flask test client with 5 sims (active_count=3)."""
    from web_gui import app as flask_app, set_instruments, set_active_count

    sims = []
    for i in range(5):
        s = InstrumentSim(number=i + 1, port=_next_port())
        s.cycle_duration = 10
        sims.append(s)

    set_instruments(sims)
    set_active_count(3)

    with flask_app.test_client() as client:
        yield client, sims

    # Cleanup: force all sims to standby
    for s in sims:
        s.force_standby()


# Marker registration
def pytest_configure(config):
    config.addinivalue_line("markers", "slow: marks tests that wait for cycle completion (~10-120s)")
