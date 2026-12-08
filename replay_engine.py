"""
Replay engine for the Modbus instrument simulator.

Manages sequential replay of parsed log events, providing time compression
and progress tracking. Used by InstrumentSim in replay mode.
"""
import logging
from typing import Optional, Tuple, List

logger = logging.getLogger(__name__)


class ReplayEngine:
    """Manages replay for one instrument, works with InstrumentSim.

    Events are consumed sequentially as the host software sends commands.
    Each command triggers one cycle, which consumes one ReplayEvent.
    """

    def __init__(self, events: list, time_compression: int = 1000):
        """
        Args:
            events: List of ReplayEvent objects from log_parser.
            time_compression: Factor to compress real time.
                1000 = 53 min -> 3.2 sec. Minimum compressed duration is 2 sec.
        """
        self.events = list(events)
        self.time_compression = max(1, time_compression)
        self._pointer = 0
        self._last_event = None

    def has_next(self) -> bool:
        """Check if there are more events to replay."""
        return self._pointer < len(self.events)

    def get_next_event(self):
        """Get the next replay event and advance the pointer.

        Returns:
            ReplayEvent or None if exhausted.
        """
        if not self.has_next():
            return None
        event = self.events[self._pointer]
        self._pointer += 1
        self._last_event = event
        logger.info(f"Replay event {self._pointer}/{len(self.events)}: "
                     f"{event.task_name} {event.task_index} ({event.outcome})")
        return event

    def peek_next_event(self):
        """Look at the next event without advancing the pointer.

        Returns:
            ReplayEvent or None if exhausted.
        """
        if not self.has_next():
            return None
        return self.events[self._pointer]

    def get_compressed_duration(self, event) -> float:
        """Calculate compressed duration for an event.

        Returns max(2.0, real_duration / compression_factor).
        The minimum ensures the host software's polling loop catches the active status.
        """
        compressed = event.real_duration_sec / self.time_compression
        return max(2.0, compressed)

    def get_progress(self) -> Tuple[int, int]:
        """Return (current_index, total_events)."""
        return self._pointer, len(self.events)

    def get_last_event(self):
        """Return the most recently consumed event."""
        return self._last_event

    def reset(self):
        """Reset the replay pointer to the beginning."""
        self._pointer = 0
        self._last_event = None
        logger.info("Replay engine reset")

    @property
    def total_events(self) -> int:
        return len(self.events)

    @property
    def current_index(self) -> int:
        return self._pointer

    @property
    def is_exhausted(self) -> bool:
        return self._pointer >= len(self.events)

    def summary(self) -> dict:
        """Return a summary dict for API responses."""
        progress = self.get_progress()
        return {
            "current": progress[0],
            "total": progress[1],
            "exhausted": self.is_exhausted,
            "last_event": (
                f"{self._last_event.task_name} {self._last_event.task_index} ({self._last_event.outcome})"
                if self._last_event else None
            ),
            "time_compression": self.time_compression,
        }
