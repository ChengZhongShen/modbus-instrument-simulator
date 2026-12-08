"""
Modbus Instrument Simulator - Entry Point.

Starts 1-5 simulated instruments, each with its own Modbus TCP server
and a shared Flask web dashboard for control.

Usage:
    python app.py [count]
    python app.py 3                    # 3 instruments (default)
    python app.py 5                    # 5 instruments
    python app.py --replay logfile.txt # auto-load log for replay
    python app.py 3 --replay log.txt   # 3 instruments + replay
"""
import sys
import os
import signal
import logging
import argparse

# Add project directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from instrument_sim import InstrumentSim
from modbus_server import create_modbus_server
from web_gui import app, set_instruments, set_active_count

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(name)s] %(levelname)s: %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger('simulator')

BASE_PORT = 502
WEB_PORT = 5001
MAX_INSTRUMENTS = 5


def auto_load_replay(sim, file_path, session=0, time_compression=1000):
    """Auto-load a log file for replay on the given instrument sim."""
    from log_parser import parse_log_file
    from replay_engine import ReplayEngine

    sessions, metadata = parse_log_file(file_path)
    if not sessions:
        logger.error(f"No sessions found in {file_path}")
        return False

    if session >= len(sessions):
        logger.error(f"Session {session} not found (have {len(sessions)} sessions)")
        return False

    s = sessions[session]
    engine = ReplayEngine(s.events, time_compression=time_compression)
    sim.set_replay_engine(engine)
    logger.info(f"Auto-loaded replay on Instrument #{sim.number}: "
                f"session {session}, {s.total_events} events, "
                f"{time_compression}x compression")
    return True


def main():
    parser = argparse.ArgumentParser(description='Modbus Instrument Simulator')
    parser.add_argument('count', nargs='?', type=int, default=3,
                        help=f'Number of instruments (1-{MAX_INSTRUMENTS}, default 3)')
    parser.add_argument('--replay', type=str, default=None,
                        help='Auto-load log file for replay on instrument 1')
    parser.add_argument('--replay-session', type=int, default=0,
                        help='Session index to replay (default 0)')
    parser.add_argument('--replay-speed', type=int, default=1000,
                        help='Time compression factor (default 1000)')
    args = parser.parse_args()

    count = max(1, min(MAX_INSTRUMENTS, args.count))

    logger.info(f"Starting Modbus Instrument Simulator with {count} instrument(s)")

    # Create instrument simulators
    sims = []
    server_threads = []
    for i in range(MAX_INSTRUMENTS):
        port = BASE_PORT + i
        sim = InstrumentSim(number=i + 1, port=port)
        sims.append(sim)

    # Start Modbus server threads for all instruments
    for sim in sims:
        t = create_modbus_server(sim, sim.port)
        server_threads.append(t)
        logger.info(f"Instrument #{sim.number} -> Modbus TCP port {sim.port}")

    # Register instruments with web GUI
    set_instruments(sims)
    set_active_count(count)

    # Auto-load replay if specified
    if args.replay:
        if auto_load_replay(sims[0], args.replay,
                            session=args.replay_session,
                            time_compression=args.replay_speed):
            # Also store in web_gui's replay_sessions for the UI
            from log_parser import parse_log_file
            sessions, metadata = parse_log_file(args.replay)
            from web_gui import replay_sessions
            replay_sessions[1] = {
                "sessions": sessions,
                "metadata": metadata,
                "file_path": args.replay,
            }

    # Handle Ctrl+C
    def shutdown(signum, frame):
        logger.info("Shutting down simulator...")
        # Force all instruments to standby
        for sim in sims:
            sim.force_standby()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)

    logger.info(f"Web dashboard: http://localhost:{WEB_PORT}")
    logger.info(f"Modbus ports: {BASE_PORT}-{BASE_PORT + MAX_INSTRUMENTS - 1}")
    logger.info("Press Ctrl+C to stop")

    # Start Flask (blocking in main thread)
    app.run(host='0.0.0.0', port=WEB_PORT, debug=False, use_reloader=False)


if __name__ == '__main__':
    main()
