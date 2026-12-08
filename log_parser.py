"""
Parse instrument log files into structured replay events for the simulator.

Supports the plain-text log files produced by the simulator's companion
host software (see examples/logs/ for synthetic samples). Each log file may
contain multiple testing sessions separated by "Protocol Stopped".
"""
import re
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Tuple, Optional, Dict

logger = logging.getLogger(__name__)

# Generic display names for task names found in logs (optional cosmetics;
# unknown names are shown as-is).
DISPLAY_NAMES = {
    "ModeA": "Mode A",
    "ModeB": "Mode B",
    "ModeC": "Mode C",
    "ModeD": "Mode D",
    "ModeE": "Mode E",
    "ModeF": "Mode F",
    "ModeG": "Mode G",
    "CalA": "Calibration A",
    "CalB": "Calibration B",
}


@dataclass
class ReplayEvent:
    """One complete measurement cycle with its outcome."""
    task_name: str           # e.g. "ModeA", "ModeB", "CalA", "CalB"
    task_index: int          # 1-based repetition number
    start_timestamp: Optional[datetime]
    end_timestamp: Optional[datetime]
    real_duration_sec: float  # seconds between start and data/error
    outcome: str             # "data", "hw_error", "status_error"
    data: Dict[str, float] = field(default_factory=dict)
    # Keys: concentration, level_a, level_b, rate, index_a, index_b, total_a, total_b

    @property
    def display_name(self):
        """Task name suitable for display."""
        return DISPLAY_NAMES.get(self.task_name, self.task_name)


@dataclass
class ReplaySession:
    """A continuous testing session from a log file, delimited by Protocol Stopped."""
    session_index: int
    events: List[ReplayEvent]
    metadata: Dict = field(default_factory=dict)

    @property
    def total_events(self):
        return len(self.events)

    @property
    def start_time(self):
        return self.events[0].start_timestamp if self.events else None

    @property
    def end_time(self):
        return self.events[-1].end_timestamp if self.events else None

    @property
    def total_duration_sec(self):
        if self.start_time and self.end_time:
            return (self.end_time - self.start_time).total_seconds()
        return 0

    def summary(self):
        """Return a short summary string for display."""
        if not self.events:
            return "Empty session"
        first = self.events[0]
        last = self.events[-1]
        outcomes = {}
        for e in self.events:
            outcomes[e.outcome] = outcomes.get(e.outcome, 0) + 1
        outcome_str = ", ".join(f"{k}:{v}" for k, v in sorted(outcomes.items()))
        return f"Session {self.session_index}: {self.total_events} events ({outcome_str}), {first.task_name} 1 -> {last.task_name} {last.task_index}"


# Timestamp pattern: 2026-01-01 13:44:43,575
TS_PATTERN = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})')

# Task start pattern: "Starting ModeA 1", "Starting ModeB 3", "Starting CalA 2"
TASK_START_PATTERN = re.compile(
    r'Starting (ModeA|ModeB|ModeC|ModeD|ModeE|ModeF|ModeG|CalA|CalB) (\d+)'
)


def parse_timestamp(ts_str: str) -> datetime:
    """Parse log timestamp string to datetime."""
    return datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S,%f')


def parse_data_line(line: str) -> Dict[str, float]:
    """Parse a test data values line into a dict.

    Input format: '   0.01  0.1179     588     588     194  0.0775  0.1333     531'
    """
    parts = line.split()
    if len(parts) != 8:
        logger.warning(f"Unexpected data line format ({len(parts)} values): {line.strip()}")
        return {}
    keys = ['concentration', 'level_a', 'level_b', 'rate',
            'index_a', 'index_b', 'total_a', 'total_b']
    result = {}
    for k, v in zip(keys, parts):
        try:
            result[k] = float(v)
        except ValueError:
            result[k] = 0.0
    return result


def parse_log_file(file_path: str) -> Tuple[List[ReplaySession], Dict]:
    """Parse an instrument log file into sessions of replay events.

    Args:
        file_path: Path to the log file.

    Returns:
        Tuple of (sessions_list, metadata_dict).
        metadata may contain: serial_no, measure_range, config.
    """
    with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
        lines = f.readlines()

    metadata = _parse_metadata(lines)
    sessions = []
    current_events: List[ReplayEvent] = []
    pending_task = None  # (task_name, task_index, start_timestamp)
    session_idx = 0
    in_protocol = False

    i = 0
    while i < len(lines):
        line = lines[i].rstrip('\n\r')

        # Extract timestamp from line
        ts_match = TS_PATTERN.search(line)
        timestamp = parse_timestamp(ts_match.group(1)) if ts_match else None

        # Check for "Starting X N" — begins a new task cycle
        task_match = TASK_START_PATTERN.search(line)
        if task_match:
            if not in_protocol:
                # Start of a new session
                in_protocol = True
                if current_events:
                    # Shouldn't happen, but save any orphaned events
                    sessions.append(ReplaySession(
                        session_index=session_idx,
                        events=list(current_events),
                        metadata=metadata,
                    ))
                    session_idx += 1
                    current_events = []

            task_name = task_match.group(1)
            task_index = int(task_match.group(2))

            # If there's a pending task without data, it was interrupted by this start
            # (shouldn't normally happen, but handle gracefully)
            if pending_task is not None:
                logger.debug(f"Implicit end of {pending_task[0]} {pending_task[1]} (interrupted)")

            pending_task = (task_name, task_index, timestamp)
            i += 1
            continue

        # Check for "test_data:" block — successful measurement outcome
        if 'test_data:' in line and pending_task is not None:
            # Line i:   "test_data:"
            # Line i+1: header ("  CONC  LEVEL_A  LEVEL_B    RATE  INDEX_A  INDEX_B  TOTAL_A  TOTAL_B")
            # Line i+2: values ("   0.01  0.1179     588     588     194  0.0775  0.1333     531")
            if i + 2 < len(lines):
                data_line = lines[i + 2].strip()
                data = parse_data_line(data_line)
            else:
                data = {}

            task_name, task_index, start_ts = pending_task
            duration = 0.0
            if timestamp and start_ts:
                duration = (timestamp - start_ts).total_seconds()

            event = ReplayEvent(
                task_name=task_name,
                task_index=task_index,
                start_timestamp=start_ts,
                end_timestamp=timestamp,
                real_duration_sec=duration,
                outcome="data",
                data=data,
            )
            current_events.append(event)
            pending_task = None
            i += 3  # skip test_data: + header + data line
            continue

        # Check for "Instrument HardWare error" — hardware error outcome
        if 'Instrument HardWare error' in line and pending_task is not None:
            task_name, task_index, start_ts = pending_task
            duration = 0.0
            if timestamp and start_ts:
                duration = (timestamp - start_ts).total_seconds()

            event = ReplayEvent(
                task_name=task_name,
                task_index=task_index,
                start_timestamp=start_ts,
                end_timestamp=timestamp,
                real_duration_sec=duration,
                outcome="hw_error",
            )
            current_events.append(event)
            pending_task = None
            i += 1
            continue

        # Check for "Instrument Status Error" — status error (may not have pending task)
        if 'Instrument Status Error' in line:
            if pending_task is not None:
                task_name, task_index, start_ts = pending_task
                duration = 0.0
                if timestamp and start_ts:
                    duration = (timestamp - start_ts).total_seconds()
                event = ReplayEvent(
                    task_name=task_name,
                    task_index=task_index,
                    start_timestamp=start_ts,
                    end_timestamp=timestamp,
                    real_duration_sec=duration,
                    outcome="status_error",
                )
                current_events.append(event)
                pending_task = None
            i += 1
            continue

        # Check for "The Protocol Stopped" — session boundary
        if 'The Protocol Stopped' in line:
            # Save any pending task as interrupted
            if pending_task is not None:
                task_name, task_index, start_ts = pending_task
                duration = 0.0
                if timestamp and start_ts:
                    duration = (timestamp - start_ts).total_seconds()
                event = ReplayEvent(
                    task_name=task_name,
                    task_index=task_index,
                    start_timestamp=start_ts,
                    end_timestamp=timestamp,
                    real_duration_sec=duration,
                    outcome="hw_error",
                )
                current_events.append(event)
                pending_task = None

            if in_protocol and current_events:
                sessions.append(ReplaySession(
                    session_index=session_idx,
                    events=list(current_events),
                    metadata=metadata,
                ))
                session_idx += 1
                current_events = []

            in_protocol = False
            i += 1
            continue

        i += 1

    # Final session (if log ends without "Protocol Stopped")
    if pending_task is not None:
        task_name, task_index, start_ts = pending_task
        event = ReplayEvent(
            task_name=task_name,
            task_index=task_index,
            start_timestamp=start_ts,
            end_timestamp=None,
            real_duration_sec=0,
            outcome="data",
        )
        current_events.append(event)

    if in_protocol and current_events:
        sessions.append(ReplaySession(
            session_index=session_idx,
            events=list(current_events),
            metadata=metadata,
        ))

    logger.info(f"Parsed {len(sessions)} sessions from {file_path}")
    for s in sessions:
        logger.info(f"  {s.summary()}")

    return sessions, metadata


def _parse_metadata(lines: list) -> Dict:
    """Extract metadata from the config block at the start of the log."""
    metadata = {}
    in_config = False
    config_lines = []

    for line in lines:
        if 'The protocal config:' in line:
            in_config = True
            continue
        if in_config:
            stripped = line.strip()
            # Config block ends when we hit a regular log line (timestamp pattern at start)
            if TS_PATTERN.match(stripped) or stripped.startswith('202') or stripped == '':
                if not stripped.startswith("'") and not stripped.startswith('"'):
                    in_config = False
                    continue
            config_lines.append(stripped)

    # Parse simple key-value pairs from config
    config_text = ' '.join(config_lines)
    for pattern, key in [
        (r"'SerialNo':\s*'([^']*)'", 'serial_no'),
        (r"'MeasureRange':\s*(\d+)", 'measure_range'),
        (r"'InstrumentID':\s*(\d+)", 'instrument_id'),
        (r"'InspectorName':\s*'([^']*)'", 'inspector_name'),
    ]:
        m = re.search(pattern, config_text)
        if m:
            metadata[key] = m.group(1)

    return metadata
