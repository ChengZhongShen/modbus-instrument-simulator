"""
Modbus TCP server wrapper for pymodbus 2.2.0.

Creates a ModbusSlaveContext backed by an InstrumentSim's register datastore.
Wraps setValues to intercept client writes and trigger the instrument state machine.
"""
import logging
import threading

from pymodbus.datastore import ModbusSlaveContext, ModbusSequentialDataBlock, ModbusServerContext
from pymodbus.server.sync import StartTcpServer

from instrument_sim import InstrumentSim, DATASTORE_SIZE

logger = logging.getLogger(__name__)

# Modbus unit ID served by every instrument (host software must use this unit)
UNIT_ID = 11


class InstrumentDataBlock(ModbusSequentialDataBlock):
    """
    Custom data block that delegates reads/writes to an InstrumentSim.

    pymodbus 2.2.0 uses ModbusSequentialDataBlock internally.
    We subclass it to intercept getValues/setValues.
    """

    def __init__(self, sim):
        # Initialize with zero-mode addressing (address 0 based)
        # The parent expects (start_address, values_list)
        super().__init__(0x00, [0] * DATASTORE_SIZE)
        self.sim = sim

    def getValues(self, address, count=1):
        """Read registers from the instrument sim."""
        return self.sim.read_registers(address, count)

    def setValues(self, address, values):
        """Write registers to the instrument sim (triggers state machine)."""
        self.sim.write_registers(address, values)

    def validate(self, address, count=1):
        """Validate that the address range is within bounds."""
        return address >= 0 and (address + count) <= DATASTORE_SIZE


def create_modbus_server(sim, port):
    """
    Create and return a Modbus TCP server for the given InstrumentSim.

    The server listens on all interfaces (0.0.0.0) at the specified port.
    It runs in a daemon thread so it will be killed when the main thread exits.

    Args:
        sim: InstrumentSim instance
        port: TCP port to listen on

    Returns:
        threading.Thread: The server thread (already started)
    """
    # Create data block that delegates to the sim
    data_block = InstrumentDataBlock(sim)

    # Create slave context with zero_mode=True for 0-based addressing
    slave_context = ModbusSlaveContext(
        hr=data_block,
        zero_mode=True,
    )

    # Register the slave at unit ID 11
    server_context = ModbusServerContext(slaves={UNIT_ID: slave_context}, single=False)

    def run_server():
        logger.info(f"Instrument #{sim.number}: Starting Modbus TCP server on port {port}")
        try:
            StartTcpServer(context=server_context, address=("0.0.0.0", port))
        except Exception as e:
            logger.error(f"Instrument #{sim.number}: Modbus server error on port {port}: {e}")

    server_thread = threading.Thread(
        target=run_server,
        daemon=True,
        name=f"ModbusServer-{port}"
    )
    server_thread.start()
    return server_thread
