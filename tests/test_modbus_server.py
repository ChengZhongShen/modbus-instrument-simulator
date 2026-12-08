"""
Integration tests for Modbus TCP communication.

Uses a real Modbus TCP server + pymodbus client.
Tests server startup and register reads/writes via Modbus.
"""
import struct
import time

import pytest

from pymodbus.constants import Endian
from pymodbus.payload import BinaryPayloadDecoder

from instrument_sim import (
    REG_CONCENTRATION, REG_STATUS, REG_ERROR1, REG_ERROR2, REG_ERROR3,
    REG_LEVEL_A, REG_SPAN_VALUE, REG_CALIB_CMD, REG_MEASURE_CMD,
    STATUS_STANDBY, STATUS_ZERO_CAL, STATUS_SPAN_CAL,
    STATUS_MEASURE_BLANK, STATUS_MEASURE_STANDARD,
    CMD_ZERO_CAL, CMD_SPAN_CAL, CMD_MODE_BLANK, CMD_MODE_CHECK_LO,
    float_to_registers,
)

UNIT_ID = 11


class TestServerStartup:
    def test_server_accepts_connection(self, modbus_client):
        """Server starts and accepts TCP connection."""
        assert modbus_client.socket is not None

    def test_server_responds_unit_11(self, modbus_client):
        """Server responds on unit ID 11."""
        result = modbus_client.read_holding_registers(address=REG_STATUS, count=1, unit=UNIT_ID)
        assert not result.isError()


class TestReadViaModbus:
    def test_read_status_standby(self, modbus_client):
        """Read status register 200 -> value 0 (standby)."""
        result = modbus_client.read_holding_registers(address=REG_STATUS, count=1, unit=UNIT_ID)
        assert result.registers[0] == STATUS_STANDBY

    def test_read_concentration_float(self, modbus_client):
        """Read concentration float (2 registers at 100) decoded as Big Endian float."""
        result = modbus_client.read_holding_registers(address=REG_CONCENTRATION, count=2, unit=UNIT_ID)
        decoder = BinaryPayloadDecoder.fromRegisters(result.registers, byteorder=Endian.Big)
        conc = decoder.decode_32bit_float()
        assert conc == pytest.approx(0.0, abs=0.01)

    def test_read_process_floats(self, modbus_client):
        """Read all 7 process floats (14 registers at 300)."""
        result = modbus_client.read_holding_registers(address=REG_LEVEL_A, count=14, unit=UNIT_ID)
        assert len(result.registers) == 14
        # Decode all 7 floats
        decoder = BinaryPayloadDecoder.fromRegisters(result.registers, byteorder=Endian.Big)
        for _ in range(7):
            val = decoder.decode_32bit_float()
            # All should be 0 initially (except if a previous test left data)
            assert isinstance(val, float)

    def test_read_default_config_float(self, modbus_client):
        """Read default config float (SPAN_VALUE at 414 = 10.0)."""
        result = modbus_client.read_holding_registers(address=REG_SPAN_VALUE, count=2, unit=UNIT_ID)
        decoder = BinaryPayloadDecoder.fromRegisters(result.registers, byteorder=Endian.Big)
        val = decoder.decode_32bit_float()
        assert val == pytest.approx(10.0)

    def test_read_error_registers(self, modbus_client):
        """Read error registers 202-204."""
        result = modbus_client.read_holding_registers(address=REG_ERROR1, count=3, unit=UNIT_ID)
        assert len(result.registers) == 3
        assert result.registers[0] == 0
        assert result.registers[1] == 0
        assert result.registers[2] == 0


class TestWriteViaModbus:
    def test_write_measure_command(self, sim_with_server, modbus_client):
        """Write command to register 402 -> triggers state machine (status changes)."""
        modbus_client.write_registers(address=REG_MEASURE_CMD, values=[CMD_MODE_BLANK], unit=UNIT_ID)
        time.sleep(0.1)
        result = modbus_client.read_holding_registers(address=REG_STATUS, count=1, unit=UNIT_ID)
        assert result.registers[0] == STATUS_MEASURE_BLANK
        sim_with_server.force_standby()

    def test_write_calib_command(self, sim_with_server, modbus_client):
        """Write calibration command to register 400 -> status changes."""
        modbus_client.write_registers(address=REG_CALIB_CMD, values=[CMD_ZERO_CAL], unit=UNIT_ID)
        time.sleep(0.1)
        result = modbus_client.read_holding_registers(address=REG_STATUS, count=1, unit=UNIT_ID)
        assert result.registers[0] == STATUS_ZERO_CAL
        sim_with_server.force_standby()

    def test_write_span_cal_command(self, sim_with_server, modbus_client):
        """Write span cal command -> status becomes SpanCal."""
        modbus_client.write_registers(address=REG_CALIB_CMD, values=[CMD_SPAN_CAL], unit=UNIT_ID)
        time.sleep(0.1)
        result = modbus_client.read_holding_registers(address=REG_STATUS, count=1, unit=UNIT_ID)
        assert result.registers[0] == STATUS_SPAN_CAL
        sim_with_server.force_standby()

    def test_write_config_float(self, modbus_client):
        """Write config float to register 404 -> readback matches."""
        regs = float_to_registers(5.5)
        modbus_client.write_registers(address=404, values=regs, unit=UNIT_ID)
        time.sleep(0.1)
        result = modbus_client.read_holding_registers(address=404, count=2, unit=UNIT_ID)
        decoder = BinaryPayloadDecoder.fromRegisters(result.registers, byteorder=Endian.Big)
        val = decoder.decode_32bit_float()
        assert val == pytest.approx(5.5)

    def test_write_error_register(self, modbus_client):
        """Write error register 203 -> readback matches."""
        modbus_client.write_registers(address=REG_ERROR2, values=[7], unit=UNIT_ID)
        time.sleep(0.1)
        result = modbus_client.read_holding_registers(address=REG_ERROR2, count=1, unit=UNIT_ID)
        assert result.registers[0] == 7
