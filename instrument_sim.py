"""
Per-instrument state machine and data generation for the Modbus instrument simulator.

Each InstrumentSim owns a register datastore (0-439 holding registers)
and runs a measurement cycle in a background thread when commanded.

The simulated device is a generic multi-parameter measurement instrument: the primary
measurement is a "concentration" value (mg/L), supported by a set of
internal process floats (levels, rates, indexes, totals).
"""
import struct
import threading
import time
import logging
import random

logger = logging.getLogger(__name__)

# Status values (register 200)
STATUS_STANDBY = 0
STATUS_MEASURE_BLANK = 2      # Blank measurement
STATUS_MEASURE_STANDARD = 3   # Standard / Check-Low / Trace / Check-High / Verify measurement
STATUS_ZERO_CAL = 4           # Zero calibration
STATUS_SPAN_CAL = 5           # Span calibration

# Measurement mode command values (written to register 402)
CMD_MODE_SAMPLE = 1
CMD_MODE_BLANK = 2
CMD_MODE_STANDARD = 3
CMD_MODE_CHECK_LO = 4
CMD_MODE_TRACE = 5
CMD_MODE_CHECK_HI = 6
CMD_MODE_VERIFY = 7

# Calibration command values (written to register 400)
CMD_ZERO_CAL = 1
CMD_SPAN_CAL = 2

# Concentration base values per measurement mode
CONC_BASE = {
    CMD_MODE_BLANK: 0.0,
    CMD_MODE_STANDARD: 10.0,
    CMD_MODE_CHECK_LO: 10.0,
    CMD_MODE_TRACE: 4.0,
    CMD_MODE_CHECK_HI: 16.0,
    CMD_MODE_VERIFY: 10.0,
}

# LEVEL_A base values per mode (separated to avoid key collision:
# CMD_SPAN_CAL==CMD_MODE_BLANK==2, so they must be in separate dicts)
CAL_LEVEL_BASE = {
    CMD_ZERO_CAL: 0.100,
    CMD_SPAN_CAL: 0.200,
}

MEASURE_LEVEL_BASE = {
    CMD_MODE_BLANK: 0.100,
    CMD_MODE_STANDARD: 0.200,
    CMD_MODE_CHECK_LO: 0.200,
    CMD_MODE_TRACE: 0.140,
    CMD_MODE_CHECK_HI: 0.260,
    CMD_MODE_VERIFY: 0.200,
}

# Register addresses
REG_CONCENTRATION = 100  # float: measurement value (mg/L)
REG_STATUS = 200         # int: device state (see STATUS_* constants)
REG_ERROR1 = 202
REG_ERROR2 = 203
REG_ERROR3 = 204
# Process floats (each a 32-bit float spanning two registers)
REG_LEVEL_A = 300
REG_LEVEL_B = 302
REG_RATE = 304
REG_INDEX_A = 306
REG_INDEX_B = 308
REG_TOTAL_A = 310
REG_TOTAL_B = 312
# Command registers
REG_CALIB_CMD = 400
REG_MEASURE_CMD = 402
# Config registers (calibration coefficients / values)
REG_ZERO_CAL_TIMES = 404
REG_ZERO_CAL_DEL_TIMES = 406
REG_SPAN_CAL_TIMES = 408
REG_SPAN_CAL_DEL_TIMES = 410
REG_ZERO_COEF = 412
REG_SPAN_VALUE = 414
REG_SPAN_COEF = 416
REG_EXTERNAL_START = 418

DATASTORE_SIZE = 440  # covers all registers up to REG_EXTERNAL_START (418) with slack


def float_to_registers(value):
    """Convert a 32-bit float to two 16-bit registers (Big Endian)."""
    packed = struct.pack('>f', value)
    regs = struct.unpack('>HH', packed)
    return list(regs)


def registers_to_float(reg_high, reg_low):
    """Convert two 16-bit registers (Big Endian) to a 32-bit float."""
    packed = struct.pack('>HH', reg_high, reg_low)
    value = struct.unpack('>f', packed)[0]
    return value


class InstrumentSim:
    """Simulates one instrument with its own register datastore."""

    def __init__(self, number, port):
        self.number = number
        self.port = port
        self.lock = threading.Lock()

        # Register datastore: list of 16-bit integers
        self.registers = [0] * DATASTORE_SIZE

        # Configurable parameters with sensible defaults
        self.D01 = 0.0    # concentration offset
        self.D02 = 0.0    # concentration drift per minute
        self.I01 = 0.0    # LEVEL_A offset
        self.I02 = 300.0  # LEVEL_B base
        self.I03 = 200.0  # RATE base
        self.I04 = 100.0  # INDEX_A base
        self.I05 = 0.050  # INDEX_B base
        self.I06 = 0.200  # TOTAL_A base
        self.I07 = 300.0  # TOTAL_B base

        self.cycle_duration = 180  # seconds (3 min default)
        self.timeout_enabled = False
        self._fail_next = False  # When True, next cycle produces out-of-spec data
        self._cancelled = False

        # Calibration config registers - set some defaults
        self._write_float(REG_SPAN_VALUE, 10.0)  # Span standard value (mg/L)
        self._write_float(REG_ZERO_COEF, 1.0)
        self._write_float(REG_SPAN_COEF, 1.0)

        # Cycle state
        self._cycle_thread = None
        self._cycle_start_time = None
        self._current_mode = None

        # Mode name lookup for display
        self._mode_name = "Standby"

        # Replay mode
        self._replay_mode = False
        self._replay_engine = None

    # ---- Register access (thread-safe) ----

    def read_registers(self, address, count):
        """Read count registers starting at address. Returns list of ints."""
        with self.lock:
            return list(self.registers[address:address + count])

    def write_registers(self, address, values):
        """Write values to registers starting at address. Triggers state machine."""
        # Handle timeout simulation
        if self.timeout_enabled:
            # Silently drop writes - client will get timeout
            return

        with self.lock:
            for i, v in enumerate(values):
                if address + i < DATASTORE_SIZE:
                    self.registers[address + i] = v & 0xFFFF

        # Check for command writes (outside lock to avoid deadlock)
        # Note: calibration and measurement commands may share the same integer
        # values (e.g. CMD_SPAN_CAL == CMD_MODE_BLANK == 2), so we must
        # dispatch based on address, not just the command value.
        if address == REG_CALIB_CMD and len(values) >= 1:
            cmd = values[0]
            if cmd == CMD_ZERO_CAL:
                self._start_calibration(CMD_ZERO_CAL)
            elif cmd == CMD_SPAN_CAL:
                self._start_calibration(CMD_SPAN_CAL)
        elif address == REG_MEASURE_CMD and len(values) >= 1:
            cmd = values[0]
            if cmd in (CMD_MODE_SAMPLE, CMD_MODE_BLANK, CMD_MODE_STANDARD,
                       CMD_MODE_CHECK_LO, CMD_MODE_TRACE, CMD_MODE_CHECK_HI,
                       CMD_MODE_VERIFY):
                self._start_measurement(cmd)

    def _write_float(self, address, value):
        """Write a float value to two consecutive registers (internal, no lock)."""
        regs = float_to_registers(value)
        self.registers[address] = regs[0]
        self.registers[address + 1] = regs[1]

    def _read_float(self, address):
        """Read a float from two consecutive registers (internal, no lock)."""
        return registers_to_float(self.registers[address], self.registers[address + 1])

    def write_float(self, address, value):
        """Write a float value to two consecutive registers (thread-safe)."""
        with self.lock:
            self._write_float(address, value)

    def read_float(self, address):
        """Read a float from two consecutive registers (thread-safe)."""
        with self.lock:
            return self._read_float(address)

    # ---- State machine ----

    def _start_calibration(self, cmd):
        """Start a calibration cycle (command from register 400)."""
        if cmd == CMD_ZERO_CAL:
            status_val = STATUS_ZERO_CAL
            mode_name = "Zero Calibration"
        elif cmd == CMD_SPAN_CAL:
            status_val = STATUS_SPAN_CAL
            mode_name = "Span Calibration"
        else:
            return
        self._launch_cycle(cmd, status_val, mode_name)

    def _start_measurement(self, cmd):
        """Start a measurement cycle (command from register 402)."""
        if cmd == CMD_MODE_BLANK:
            status_val = STATUS_MEASURE_BLANK
            mode_name = "Blank Measurement"
        elif cmd in (CMD_MODE_STANDARD, CMD_MODE_CHECK_LO, CMD_MODE_TRACE,
                     CMD_MODE_CHECK_HI, CMD_MODE_VERIFY):
            status_val = STATUS_MEASURE_STANDARD
            names = {
                CMD_MODE_STANDARD: "Standard Measurement",
                CMD_MODE_CHECK_LO: "Check Low Measurement",
                CMD_MODE_TRACE: "Trace Measurement",
                CMD_MODE_CHECK_HI: "Check High Measurement",
                CMD_MODE_VERIFY: "Verify Measurement",
            }
            mode_name = names.get(cmd, "Measurement")
        else:
            return
        self._launch_cycle(cmd, status_val, mode_name)

    def _launch_cycle(self, mode, status_val, mode_name):
        """Start a measurement/calibration cycle in a background thread."""
        # If a cycle is already running, ignore the new command
        if self._cycle_thread is not None and self._cycle_thread.is_alive():
            logger.warning(f"Instrument #{self.number}: Cycle already running, ignoring command {mode}")
            return

        self._current_mode = mode
        self._mode_name = mode_name
        self._cancelled = False

        self._cycle_thread = threading.Thread(
            target=self._run_cycle,
            args=(status_val, mode),
            daemon=True,
            name=f"Instrument-{self.number}-cycle"
        )
        self._cycle_thread.start()

    def _run_cycle(self, status_val, mode):
        """Background thread: run one measurement/calibration cycle."""
        # Replay mode: use exact log data instead of generating
        if self._replay_mode and self._replay_engine:
            event = self._replay_engine.get_next_event()
            if event is not None:
                self._run_replay_cycle(status_val, event)
                return
            # No more events -> fall back to generate mode
            logger.warning(f"Instrument #{self.number}: Replay events exhausted, "
                           f"falling back to generate mode")

        logger.info(f"Instrument #{self.number}: Starting cycle, mode={mode}, status={status_val}")

        # Capture start time locally (safe from force_standby clearing it)
        cycle_start = time.time()

        # Set status register
        with self.lock:
            self.registers[REG_STATUS] = status_val
            self._cycle_start_time = cycle_start

        # Sleep for cycle duration (simulate measurement time)
        # Update concentration value progressively during the cycle
        duration = self.cycle_duration
        elapsed = 0
        while elapsed < duration and not self._cancelled:
            time.sleep(min(1.0, duration - elapsed))
            elapsed = time.time() - cycle_start
            minutes = elapsed / 60.0

            # Update concentration value periodically (for progressive reads)
            if mode in CONC_BASE:
                conc_val = self._generate_concentration(mode, minutes)
                with self.lock:
                    self._write_float(REG_CONCENTRATION, conc_val)

        # Cycle complete (or cancelled) - generate final data
        if not self._cancelled:
            minutes = duration / 60.0
            with self.lock:
                # Generate and write all data registers
                if mode in CONC_BASE:
                    conc_val = self._generate_concentration(mode, minutes)
                    self._write_float(REG_CONCENTRATION, conc_val)

                if status_val in (STATUS_ZERO_CAL, STATUS_SPAN_CAL) and mode in CAL_LEVEL_BASE:
                    lev = self._generate_level(CAL_LEVEL_BASE, mode, minutes)
                    self._write_float(REG_LEVEL_A, lev)
                elif mode in MEASURE_LEVEL_BASE:
                    lev = self._generate_level(MEASURE_LEVEL_BASE, mode, minutes)
                    self._write_float(REG_LEVEL_A, lev)

                # Process floats (always generated)
                if self._fail_next:
                    self._write_float(REG_LEVEL_B, self.I02)
                    self._write_float(REG_RATE, 9999.0)
                    self._write_float(REG_INDEX_A, 9999.0)
                    self._write_float(REG_INDEX_B, self.I05)
                    self._write_float(REG_TOTAL_A, self.I06)
                    self._write_float(REG_TOTAL_B, self.I07)
                else:
                    self._write_float(REG_LEVEL_B, self.I02)
                    self._write_float(REG_RATE, self.I03 + minutes)
                    self._write_float(REG_INDEX_A, self.I04 + minutes)
                    self._write_float(REG_INDEX_B, self.I05)
                    self._write_float(REG_TOTAL_A, self.I06)
                    self._write_float(REG_TOTAL_B, self.I07)

            # Auto-reset fail flag after data is generated
            if self._fail_next:
                self._fail_next = False
                logger.info(f"Instrument #{self.number}: Fail flag auto-reset")

        # Return to standby
        with self.lock:
            self.registers[REG_STATUS] = STATUS_STANDBY
            self._mode_name = "Standby"
            self._current_mode = None

        logger.info(f"Instrument #{self.number}: Cycle complete, back to Standby")

    def _run_replay_cycle(self, status_val, event):
        """Run one cycle using exact data from a log event."""
        logger.info(f"Instrument #{self.number}: Replay cycle - "
                     f"{event.task_name} {event.task_index} ({event.outcome})")

        cycle_start = time.time()
        compressed = self._replay_engine.get_compressed_duration(event)

        # Set status register active
        with self.lock:
            self.registers[REG_STATUS] = status_val
            self._cycle_start_time = cycle_start
            self._mode_name = f"Replay: {event.task_name} {event.task_index}"

        # Sleep for compressed duration
        elapsed = 0
        while elapsed < compressed and not self._cancelled:
            time.sleep(min(1.0, compressed - elapsed))
            elapsed = time.time() - cycle_start

        # Write data or error registers
        if not self._cancelled:
            with self.lock:
                if event.outcome == "data":
                    # Write exact log data to registers
                    d = event.data
                    if 'concentration' in d:
                        self._write_float(REG_CONCENTRATION, d['concentration'])
                    if 'level_a' in d:
                        self._write_float(REG_LEVEL_A, d['level_a'])
                    if 'level_b' in d:
                        self._write_float(REG_LEVEL_B, d['level_b'])
                    if 'rate' in d:
                        self._write_float(REG_RATE, d['rate'])
                    if 'index_a' in d:
                        self._write_float(REG_INDEX_A, d['index_a'])
                    if 'index_b' in d:
                        self._write_float(REG_INDEX_B, d['index_b'])
                    if 'total_a' in d:
                        self._write_float(REG_TOTAL_A, d['total_a'])
                    if 'total_b' in d:
                        self._write_float(REG_TOTAL_B, d['total_b'])
                elif event.outcome in ("hw_error", "status_error"):
                    # Set error registers to trigger error in main program
                    self.registers[REG_ERROR1] = 1   # bit 0 = serious fault
                    self.registers[REG_ERROR2] = 0
                    self.registers[REG_ERROR3] = 0
                    logger.info(f"Instrument #{self.number}: Replay injecting "
                                 f"{event.outcome} (error registers set)")

        # Return to standby
        with self.lock:
            self.registers[REG_STATUS] = STATUS_STANDBY
            self._mode_name = "Standby"
            self._current_mode = None

        logger.info(f"Instrument #{self.number}: Replay cycle complete ({event.outcome}), "
                     f"real={event.real_duration_sec:.0f}s -> compressed={compressed:.1f}s")

    # ---- Data generation ----

    def _generate_concentration(self, mode, minutes):
        """Generate concentration: base + D01 + D02 * minutes + small random noise."""
        base = CONC_BASE.get(mode, 0.0)
        noise = random.uniform(-0.05, 0.05)
        value = base + self.D01 + self.D02 * minutes + noise

        # Produce out-of-spec data when fail flag is set
        if self._fail_next:
            value += 100.0
            logger.info(f"Instrument #{self.number}: Generating FAIL data, concentration={value:.2f}")

        return value

    def _generate_level(self, level_base, mode, minutes):
        """Generate LEVEL_A: base + I01 + 0.001 * minutes + small noise."""
        base = level_base.get(mode, 0.0)
        noise = random.uniform(-0.0005, 0.0005)
        value = base + self.I01 + 0.001 * minutes + noise

        if self._fail_next:
            value += 10.0

        return value

    # ---- Replay mode ----

    def set_replay_engine(self, engine):
        """Attach a ReplayEngine and enable replay mode."""
        self._replay_engine = engine
        self._replay_mode = engine is not None
        if engine:
            logger.info(f"Instrument #{self.number}: Replay mode enabled, "
                        f"{engine.total_events} events, compression={engine.time_compression}x")

    def clear_replay_engine(self):
        """Disable replay mode and detach the engine."""
        self._replay_mode = False
        self._replay_engine = None
        logger.info(f"Instrument #{self.number}: Replay mode disabled")

    # ---- Status / control ----

    def get_status(self):
        """Get current instrument status as a dict (for web API)."""
        with self.lock:
            status_val = self.registers[REG_STATUS]
            conc = self._read_float(REG_CONCENTRATION)
            level_a = self._read_float(REG_LEVEL_A)
            err1 = self.registers[REG_ERROR1]
            err2 = self.registers[REG_ERROR2]
            err3 = self.registers[REG_ERROR3]

            elapsed = None
            if self._cycle_start_time is not None and status_val != STATUS_STANDBY:
                elapsed = time.time() - self._cycle_start_time

            return {
                "number": self.number,
                "port": self.port,
                "status": status_val,
                "status_name": self._mode_name,
                "concentration": round(conc, 4),
                "level_a": round(level_a, 6),
                "error1": err1,
                "error2": err2,
                "error3": err3,
                "cycle_duration": self.cycle_duration,
                "timeout_enabled": self.timeout_enabled,
                "fail_next": self._fail_next,
                "elapsed": round(elapsed, 1) if elapsed is not None else None,
                "params": {
                    "D01": self.D01,
                    "D02": self.D02,
                    "I01": self.I01,
                    "I02": self.I02,
                    "I03": self.I03,
                    "I04": self.I04,
                    "I05": self.I05,
                    "I06": self.I06,
                    "I07": self.I07,
                },
                "replay_active": self._replay_mode,
                "replay_progress": (
                    f"{self._replay_engine.current_index}/{self._replay_engine.total_events}"
                    if self._replay_engine else None
                ),
                "replay_last_event": (
                    f"{self._replay_engine.get_last_event().task_name} "
                    f"{self._replay_engine.get_last_event().task_index} "
                    f"({self._replay_engine.get_last_event().outcome})"
                    if self._replay_engine and self._replay_engine.get_last_event() else None
                ),
            }

    def force_standby(self):
        """Emergency reset to Standby state."""
        self._cancelled = True
        with self.lock:
            self.registers[REG_STATUS] = STATUS_STANDBY
            self._mode_name = "Standby"
            self._current_mode = None
        logger.info(f"Instrument #{self.number}: Force standby")

    def set_params(self, params):
        """Update D01/D02/I01-I07 parameters from a dict."""
        with self.lock:
            for key in ('D01', 'D02', 'I01', 'I02', 'I03', 'I04', 'I05', 'I06', 'I07'):
                if key in params:
                    setattr(self, key, float(params[key]))

    def set_errors(self, error1=None, error2=None, error3=None):
        """Set error register values."""
        with self.lock:
            if error1 is not None:
                self.registers[REG_ERROR1] = int(error1) & 0xFFFF
            if error2 is not None:
                self.registers[REG_ERROR2] = int(error2) & 0xFFFF
            if error3 is not None:
                self.registers[REG_ERROR3] = int(error3) & 0xFFFF

    def set_cycle_duration(self, seconds):
        """Set cycle duration in seconds."""
        self.cycle_duration = max(10, min(600, int(seconds)))

    def set_timeout(self, enabled):
        """Enable/disable timeout simulation."""
        self.timeout_enabled = bool(enabled)

    def trigger_fail(self):
        """Set fail flag for the current cycle. Returns False if in Standby."""
        with self.lock:
            if self.registers[REG_STATUS] == STATUS_STANDBY:
                return False
            self._fail_next = True
            logger.info(f"Instrument #{self.number}: Fail flag set for current cycle")
            return True
