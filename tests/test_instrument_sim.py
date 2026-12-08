"""
Unit tests for InstrumentSim — no Modbus or Flask layer.

Tests register read/write, float encoding, state machine command dispatch,
cycle completion, data generation formulas, parameters, errors, and force standby.
"""
import struct
import time

import pytest

from instrument_sim import (
    InstrumentSim, DATASTORE_SIZE,
    float_to_registers, registers_to_float,
    REG_CONCENTRATION, REG_STATUS, REG_ERROR1, REG_ERROR2, REG_ERROR3,
    REG_LEVEL_A, REG_LEVEL_B, REG_RATE, REG_INDEX_A, REG_INDEX_B, REG_TOTAL_A, REG_TOTAL_B,
    REG_CALIB_CMD, REG_MEASURE_CMD,
    REG_SPAN_VALUE, REG_ZERO_COEF, REG_SPAN_COEF,
    STATUS_STANDBY, STATUS_MEASURE_BLANK, STATUS_MEASURE_STANDARD,
    STATUS_ZERO_CAL, STATUS_SPAN_CAL,
    CMD_ZERO_CAL, CMD_SPAN_CAL,
    CMD_MODE_SAMPLE, CMD_MODE_BLANK, CMD_MODE_STANDARD,
    CMD_MODE_CHECK_LO, CMD_MODE_TRACE, CMD_MODE_CHECK_HI, CMD_MODE_VERIFY,
    CONC_BASE, CAL_LEVEL_BASE, MEASURE_LEVEL_BASE,
)


# ---- Register Read/Write ----

class TestRegisters:
    def test_initial_registers_zero(self, sim):
        """All registers should be zero except default config floats."""
        # Default config floats are at specific addresses, skip those
        config_addrs = {REG_SPAN_VALUE, REG_SPAN_VALUE + 1,
                        REG_ZERO_COEF, REG_ZERO_COEF + 1,
                        REG_SPAN_COEF, REG_SPAN_COEF + 1}
        for addr in range(DATASTORE_SIZE):
            if addr in config_addrs:
                continue
            assert sim.registers[addr] == 0, f"Register {addr} should be 0"

    def test_default_config_floats(self, sim):
        """SPAN_VALUE=10.0, ZERO_COEF=1.0, SPAN_COEF=1.0."""
        assert sim.read_float(REG_SPAN_VALUE) == pytest.approx(10.0)
        assert sim.read_float(REG_ZERO_COEF) == pytest.approx(1.0)
        assert sim.read_float(REG_SPAN_COEF) == pytest.approx(1.0)

    def test_write_read_single_register(self, sim):
        """Write a value, read it back."""
        sim.write_registers(150, [42])
        result = sim.read_registers(150, 1)
        assert result == [42]

    def test_write_values_masked_to_16bit(self, sim):
        """Values are masked to 16 bits on write."""
        sim.write_registers(150, [0x1FFFF])  # 17-bit value
        result = sim.read_registers(150, 1)
        assert result == [0xFFFF]

    def test_out_of_bounds_write_ignored(self, sim):
        """Writes at address >= DATASTORE_SIZE are silently dropped."""
        sim.write_registers(DATASTORE_SIZE, [99])
        sim.write_registers(DATASTORE_SIZE + 10, [99])
        # No error raised, nothing happened

    def test_float_write_read_roundtrip(self, sim):
        """write_float / read_float roundtrip."""
        sim.write_float(250, 3.14)
        val = sim.read_float(250)
        assert val == pytest.approx(3.14, abs=1e-4)

    def test_float_to_registers_zero(self):
        """0.0 encodes to [0, 0]."""
        assert float_to_registers(0.0) == [0, 0]

    def test_float_to_registers_one(self):
        """1.0 encodes to known Big Endian registers."""
        regs = float_to_registers(1.0)
        packed = struct.pack('>f', 1.0)
        expected = list(struct.unpack('>HH', packed))
        assert regs == expected

    def test_registers_to_float_roundtrip(self):
        """float_to_registers -> registers_to_float roundtrip."""
        for val in [0.0, 1.0, -1.0, 3.14, 100.5, 1e-6]:
            regs = float_to_registers(val)
            recovered = registers_to_float(regs[0], regs[1])
            assert recovered == pytest.approx(val, abs=1e-6)


# ---- State Machine — Command Dispatch ----

class TestCommandDispatch:
    def test_zero_cal_command(self, sim):
        """Write 1 to address 400 -> status becomes 4 (ZeroCal)."""
        sim.write_registers(REG_CALIB_CMD, [CMD_ZERO_CAL])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_ZERO_CAL
        sim.force_standby()

    def test_span_cal_command(self, sim):
        """Write 2 to address 400 -> status becomes 5 (SpanCal)."""
        sim.write_registers(REG_CALIB_CMD, [CMD_SPAN_CAL])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_SPAN_CAL
        sim.force_standby()

    def test_measure_blank_command(self, sim):
        """Write 2 to address 402 -> status becomes 2 (MeasureBlank).
        Note: value 2 at address 400 would be SpanCal, but at 402 it's MeasureBlank."""
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_BLANK])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_MEASURE_BLANK
        sim.force_standby()

    def test_measure_standard_commands(self, sim):
        """Write 4,5,6,7 to address 402 -> all produce status 3 (MeasureStandard)."""
        for cmd in [CMD_MODE_CHECK_LO, CMD_MODE_TRACE, CMD_MODE_CHECK_HI, CMD_MODE_VERIFY]:
            sim.force_standby()
            # Wait for previous cycle thread to fully terminate
            if sim._cycle_thread is not None:
                sim._cycle_thread.join(timeout=2)
            sim.write_registers(REG_MEASURE_CMD, [cmd])
            time.sleep(0.1)
            status = sim.read_registers(REG_STATUS, 1)[0]
            assert status == STATUS_MEASURE_STANDARD, f"cmd={cmd} should give status 3"
            sim.force_standby()
            if sim._cycle_thread is not None:
                sim._cycle_thread.join(timeout=2)

    def test_measure_sample_command(self, sim):
        """Write 1 (sample) to address 402 -> no state change (sample not implemented in sim)."""
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_SAMPLE])
        time.sleep(0.1)
        # CMD_MODE_SAMPLE (1) enters _start_measurement but hits else: return
        # because it's not MeasureBlank and not in the Standard group
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_STANDBY

    def test_invalid_command_value(self, sim):
        """Invalid command value (99) at 402 -> no state change."""
        sim.write_registers(REG_MEASURE_CMD, [99])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_STANDBY

    def test_write_to_non_command_address(self, sim):
        """Write to non-command address (300) -> no state change."""
        sim.write_registers(REG_LEVEL_A, [123])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_STANDBY

    def test_concurrent_cycle_command_ignored(self, sim):
        """Start a cycle, then send second command -> first cycle continues."""
        sim.write_registers(REG_CALIB_CMD, [CMD_ZERO_CAL])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_ZERO_CAL

        # Second command should be ignored (cycle already running)
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_BLANK])
        time.sleep(0.1)
        # Status should still be ZeroCal (4), not MeasureBlank (2)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_ZERO_CAL
        sim.force_standby()


# ---- Cycle Completion ----

class TestCycleCompletion:
    @pytest.mark.slow
    def test_cycle_completes_to_standby(self, sim):
        """Cycle completes and returns to Standby after ~12s."""
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_BLANK])
        time.sleep(12)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_STANDBY

    @pytest.mark.slow
    def test_concentration_data_after_cycle(self, sim):
        """Concentration data generated after cycle (value within expected range + noise)."""
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_BLANK])
        time.sleep(12)
        conc = sim.read_float(REG_CONCENTRATION)
        # Blank: conc ≈ 0.0 + D01(0) + D02(0)*min + noise(-0.05..0.05)
        assert -0.1 < conc < 0.1

    @pytest.mark.slow
    def test_level_a_data_after_cycle(self, sim):
        """LEVEL_A data generated after cycle."""
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_BLANK])
        time.sleep(12)
        lev = sim.read_float(REG_LEVEL_A)
        # Blank: LEVEL_A ≈ 0.100 + I01(0) + 0.001*min + noise
        assert 0.095 < lev < 0.110

    @pytest.mark.slow
    def test_process_data_after_cycle(self, sim):
        """Process floats generated: LEVEL_B=I02, RATE≈I03+minutes, etc."""
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_BLANK])
        time.sleep(12)
        # Default I02=300, I03=200, I04=100, I05=0.050, I06=0.200, I07=300
        level_b = sim.read_float(REG_LEVEL_B)
        rate = sim.read_float(REG_RATE)
        index_a = sim.read_float(REG_INDEX_A)
        index_b = sim.read_float(REG_INDEX_B)
        total_a = sim.read_float(REG_TOTAL_A)
        total_b = sim.read_float(REG_TOTAL_B)

        assert level_b == pytest.approx(300.0, abs=0.01)
        # RATE = I03 + minutes ≈ 200 + 10/60 ≈ 200.167
        assert rate == pytest.approx(200.0 + 10.0 / 60.0, abs=0.05)
        # INDEX_A = I04 + minutes ≈ 100.167
        assert index_a == pytest.approx(100.0 + 10.0 / 60.0, abs=0.05)
        assert index_b == pytest.approx(0.050, abs=0.001)
        assert total_a == pytest.approx(0.200, abs=0.001)
        assert total_b == pytest.approx(300.0, abs=0.01)


# ---- Data Generation Formulas ----

class TestDataGeneration:
    def _run_cycle_and_get_concentration(self, sim, cmd):
        """Helper: run a 10s cycle and return the concentration value."""
        sim.write_registers(REG_MEASURE_CMD, [cmd])
        time.sleep(12)
        return sim.read_float(REG_CONCENTRATION)

    @pytest.mark.slow
    def test_blank_concentration_formula(self, sim):
        """Blank: conc ≈ 0.0 + D01 + D02×min ± noise."""
        conc = self._run_cycle_and_get_concentration(sim, CMD_MODE_BLANK)
        assert -0.1 < conc < 0.1

    @pytest.mark.slow
    def test_check_lo_concentration_formula(self, sim):
        """Check Low: conc ≈ 10.0 + D01 + D02×min ± noise."""
        conc = self._run_cycle_and_get_concentration(sim, CMD_MODE_CHECK_LO)
        assert 9.9 < conc < 10.1

    @pytest.mark.slow
    def test_trace_concentration_formula(self, sim):
        """Trace: conc ≈ 4.0 + D01 + D02×min ± noise."""
        conc = self._run_cycle_and_get_concentration(sim, CMD_MODE_TRACE)
        assert 3.9 < conc < 4.1

    @pytest.mark.slow
    def test_check_hi_concentration_formula(self, sim):
        """Check High: conc ≈ 16.0 + D01 + D02×min ± noise."""
        conc = self._run_cycle_and_get_concentration(sim, CMD_MODE_CHECK_HI)
        assert 15.9 < conc < 16.1

    @pytest.mark.slow
    def test_verify_concentration_formula(self, sim):
        """Verify: conc ≈ 10.0 + D01 + D02×min ± noise."""
        conc = self._run_cycle_and_get_concentration(sim, CMD_MODE_VERIFY)
        assert 9.9 < conc < 10.1

    @pytest.mark.slow
    def test_level_formula_with_offset(self, sim):
        """LEVEL_A ≈ base + I01 + 0.001×min ± noise."""
        sim.I01 = 0.01  # Set LEVEL_A offset
        sim.write_registers(REG_MEASURE_CMD, [CMD_MODE_CHECK_LO])
        time.sleep(12)
        lev = sim.read_float(REG_LEVEL_A)
        # Check Low: LEVEL_A ≈ 0.200 + 0.01 + 0.001*(10/60) + noise
        assert 0.205 < lev < 0.215


# ---- Parameters & Error Registers ----

class TestParamsAndErrors:
    def test_set_params_updates_attributes(self, sim):
        """set_params({"D01": x, "D02": y}) updates attributes correctly."""
        sim.set_params({"D01": 1.5, "D02": 0.3})
        assert sim.D01 == 1.5
        assert sim.D02 == 0.3

    def test_set_params_ignores_unknown_keys(self, sim):
        """Unknown keys in set_params are ignored."""
        sim.set_params({"UNKNOWN": 99, "D01": 2.0})
        assert sim.D01 == 2.0

    def test_set_cycle_duration_clamped(self, sim):
        """set_cycle_duration clamped to [10, 600]."""
        sim.set_cycle_duration(5)
        assert sim.cycle_duration == 10
        sim.set_cycle_duration(1000)
        assert sim.cycle_duration == 600
        sim.set_cycle_duration(30)
        assert sim.cycle_duration == 30

    def test_set_errors_writes_registers(self, sim):
        """set_errors(error1=N) writes to register 202, masked to 16-bit."""
        sim.set_errors(error1=1)
        assert sim.registers[REG_ERROR1] == 1
        assert sim.registers[REG_ERROR2] == 0
        assert sim.registers[REG_ERROR3] == 0

    def test_set_errors_masked(self, sim):
        """Error values masked to 16-bit."""
        sim.set_errors(error1=0x10000)
        assert sim.registers[REG_ERROR1] == 0

    def test_errors_persist_across_cycles(self, sim):
        """Error registers persist across cycles."""
        sim.set_errors(error2=5)
        assert sim.registers[REG_ERROR2] == 5
        sim.force_standby()
        assert sim.registers[REG_ERROR2] == 5

    def test_timeout_causes_writes_to_be_dropped(self, sim):
        """set_timeout(True) causes write_registers to silently drop writes."""
        sim.set_timeout(True)
        sim.write_registers(150, [42])
        result = sim.read_registers(150, 1)
        # The write should have been dropped
        assert result == [0]


# ---- Force Standby ----

class TestForceStandby:
    def test_force_standby_during_cycle(self, sim):
        """During active cycle, force_standby() returns status to 0."""
        sim.write_registers(REG_CALIB_CMD, [CMD_ZERO_CAL])
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_ZERO_CAL

        sim.force_standby()
        time.sleep(0.1)
        assert sim.read_registers(REG_STATUS, 1)[0] == STATUS_STANDBY


# ---- get_status ----

class TestGetStatus:
    def test_get_status_idle(self, sim):
        """get_status returns expected dict keys when idle."""
        status = sim.get_status()
        assert status["number"] == 1
        assert status["status"] == STATUS_STANDBY
        assert status["status_name"] == "Standby"
        assert status["elapsed"] is None
        assert "params" in status
        assert "D01" in status["params"]

    def test_get_status_during_cycle(self, sim):
        """get_status during active cycle has elapsed != None."""
        sim.write_registers(REG_CALIB_CMD, [CMD_ZERO_CAL])
        time.sleep(0.5)
        status = sim.get_status()
        assert status["elapsed"] is not None
        assert status["elapsed"] > 0
        sim.force_standby()
