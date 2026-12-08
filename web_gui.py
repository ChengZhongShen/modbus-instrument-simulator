"""
Flask web application for the Modbus instrument simulator dashboard.

Provides a single-page dashboard and REST API for controlling
simulated instruments (parameters, errors, timeout, replay, etc.).
"""
import logging
import os

from flask import Flask, render_template, request, jsonify

logger = logging.getLogger(__name__)

app = Flask(__name__,
            template_folder=os.path.join(os.path.dirname(__file__), 'templates'))

# Global list of InstrumentSim instances, set by app.py
instruments = []
active_count = 3  # default

# Repo root (directory containing this file's package)
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# File-browsing sandbox: everything under examples/logs only
LOGS_DIR = os.path.join(PROJECT_ROOT, 'examples', 'logs')
BROWSE_ROOT = os.path.normpath(os.path.abspath(LOGS_DIR))

# Replay state: {instrument_number: {"sessions": [...], "metadata": {...}}}
replay_sessions = {}


def set_instruments(inst_list):
    """Called by app.py to register the instrument sim instances."""
    global instruments
    instruments = inst_list


def set_active_count(count):
    """Update the number of active instruments."""
    global active_count
    active_count = max(1, min(5, count))


def _resolve_browse_path(raw_path):
    """Resolve a user-supplied path within the browse sandbox.

    Returns an absolute normalized path if it is inside BROWSE_ROOT,
    otherwise None. Relative paths are resolved against BROWSE_ROOT
    so CWD does not matter.
    """
    if not raw_path:
        return None
    if not os.path.isabs(raw_path):
        raw_path = os.path.join(BROWSE_ROOT, raw_path)
    path = os.path.normpath(os.path.abspath(raw_path))
    root = os.path.normpath(BROWSE_ROOT)
    if path == root or path.startswith(root + os.sep):
        return path
    return None


@app.route('/')
def index():
    return render_template('index.html', active_count=active_count)


@app.route('/api/status')
def api_status():
    """JSON status of all active instruments."""
    result = []
    for sim in instruments[:active_count]:
        result.append(sim.get_status())
    return jsonify({"instruments": result, "active_count": active_count})


@app.route('/api/instrument/<int:n>/params', methods=['POST'])
def api_set_params(n):
    """Update D01/D02/I01-I07 parameters for instrument n (1-based)."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400
    sim = instruments[n - 1]
    data = request.get_json(force=True)
    sim.set_params(data)
    return jsonify({"ok": True})


@app.route('/api/instrument/<int:n>/errors', methods=['POST'])
def api_set_errors(n):
    """Set error register values for instrument n (1-based)."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400
    sim = instruments[n - 1]
    data = request.get_json(force=True)
    sim.set_errors(
        error1=data.get('error1'),
        error2=data.get('error2'),
        error3=data.get('error3'),
    )
    return jsonify({"ok": True})


@app.route('/api/instrument/<int:n>/timeout', methods=['POST'])
def api_set_timeout(n):
    """Toggle timeout simulation for instrument n (1-based)."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400
    sim = instruments[n - 1]
    data = request.get_json(force=True)
    sim.set_timeout(data.get('enabled', False))
    return jsonify({"ok": True})


@app.route('/api/instrument/<int:n>/duration', methods=['POST'])
def api_set_duration(n):
    """Set cycle duration (seconds) for instrument n (1-based)."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400
    sim = instruments[n - 1]
    data = request.get_json(force=True)
    sim.set_cycle_duration(data.get('duration', 180))
    return jsonify({"ok": True})


@app.route('/api/instrument/<int:n>/force_standby', methods=['POST'])
def api_force_standby(n):
    """Emergency reset instrument n (1-based) to Standby."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400
    sim = instruments[n - 1]
    sim.force_standby()
    return jsonify({"ok": True})


@app.route('/api/instrument/<int:n>/fail', methods=['POST'])
def api_trigger_fail(n):
    """Set fail flag for instrument n's current cycle. Fails if in Standby."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400
    sim = instruments[n - 1]
    if sim.trigger_fail():
        return jsonify({"ok": True})
    else:
        return jsonify({"error": "Not in cycle (Standby)"}), 400


@app.route('/api/count', methods=['POST'])
def api_set_count():
    """Change number of active instruments (1-5)."""
    data = request.get_json(force=True)
    count = int(data.get('count', 3))
    set_active_count(count)
    return jsonify({"ok": True, "active_count": active_count})


# ---- Replay API ----

@app.route('/api/replay/load', methods=['POST'])
def api_replay_load():
    """Parse a log file and store sessions for an instrument.

    Expects JSON: {"file_path": "...", "instrument": 1}
    The path must be inside the examples/logs sandbox.
    Returns: {"sessions": [...], "metadata": {...}}
    """
    from log_parser import parse_log_file

    data = request.get_json(force=True)
    file_path = data.get('file_path', '').strip()
    inst_num = int(data.get('instrument', 1))

    if not file_path:
        return jsonify({"error": "file_path is required"}), 400
    if inst_num < 1 or inst_num > active_count:
        return jsonify({"error": f"Invalid instrument number (1-{active_count})"}), 400

    resolved = _resolve_browse_path(file_path)
    if resolved is None:
        return jsonify({"error": "Path is outside the allowed logs directory "
                                 "(examples/logs)"}), 403
    file_path = resolved

    if not os.path.isfile(file_path):
        return jsonify({"error": f"File not found: {file_path}"}), 400

    try:
        sessions, metadata = parse_log_file(file_path)
    except Exception as e:
        logger.error(f"Failed to parse log file: {e}")
        return jsonify({"error": f"Parse error: {str(e)}"}), 400

    if not sessions:
        return jsonify({"error": "No sessions found in log file"}), 400

    # Store parsed sessions
    replay_sessions[inst_num] = {
        "sessions": sessions,
        "metadata": metadata,
        "file_path": file_path,
    }

    # Build response with session summaries
    session_list = []
    for s in sessions:
        session_list.append({
            "index": s.session_index,
            "events": s.total_events,
            "summary": s.summary(),
            "start_time": s.start_time.isoformat() if s.start_time else None,
            "end_time": s.end_time.isoformat() if s.end_time else None,
            "duration_sec": s.total_duration_sec,
        })

    return jsonify({
        "ok": True,
        "sessions": session_list,
        "metadata": metadata,
        "instrument": inst_num,
    })


@app.route('/api/replay/start/<int:n>', methods=['POST'])
def api_replay_start(n):
    """Enable replay mode on instrument n.

    Expects JSON: {"session": 0, "time_compression": 1000}
    """
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400

    if n not in replay_sessions:
        return jsonify({"error": "No log file loaded for this instrument. Use /api/replay/load first."}), 400

    data = request.get_json(force=True)
    session_idx = int(data.get('session', 0))
    time_compression = int(data.get('time_compression', 1000))

    sessions = replay_sessions[n]["sessions"]
    if session_idx < 0 or session_idx >= len(sessions):
        return jsonify({"error": f"Invalid session index (0-{len(sessions)-1})"}), 400

    session = sessions[session_idx]

    from replay_engine import ReplayEngine
    engine = ReplayEngine(session.events, time_compression=time_compression)

    sim = instruments[n - 1]
    sim.set_replay_engine(engine)

    return jsonify({
        "ok": True,
        "session": session_idx,
        "events": session.total_events,
        "time_compression": time_compression,
    })


@app.route('/api/replay/stop/<int:n>', methods=['POST'])
def api_replay_stop(n):
    """Disable replay mode on instrument n."""
    if n < 1 or n > active_count:
        return jsonify({"error": "Invalid instrument number"}), 400

    sim = instruments[n - 1]
    sim.clear_replay_engine()
    return jsonify({"ok": True})


@app.route('/api/replay/status')
def api_replay_status():
    """Get replay status for all instruments."""
    result = {}
    for i, sim in enumerate(instruments[:active_count], 1):
        if sim._replay_engine:
            result[str(i)] = sim._replay_engine.summary()
        else:
            loaded = i in replay_sessions
            result[str(i)] = {"active": False, "loaded": loaded}
    return jsonify({"replay": result})


# ---- File Browser API ----

@app.route('/api/browse')
def api_browse():
    """List directory contents for the replay file browser.

    Access is restricted to the examples/logs sandbox (and its subtree).
    Query param `path` (optional, defaults to the sandbox root). Relative
    paths are resolved against the sandbox root so CWD does not matter.
    """
    raw_path = request.args.get('path', BROWSE_ROOT)
    path = _resolve_browse_path(raw_path)
    if path is None:
        return jsonify({"error": "Access restricted to the examples/logs directory"}), 403

    # If path points at a file, browse its parent directory instead
    if os.path.isfile(path):
        path = os.path.dirname(path)

    if not os.path.isdir(path):
        return jsonify({"error": "Not a directory or path not found: {}".format(path)}), 400

    root = os.path.normpath(BROWSE_ROOT)
    parent = os.path.dirname(path)
    if parent == path or not path.startswith(root + os.sep):
        parent = None  # sandbox root has no parent in the browser

    dirs = []
    files = []
    error_count = 0

    try:
        entries = sorted(os.listdir(path))
    except PermissionError:
        return jsonify({"error": "Permission denied: {}".format(path)}), 400

    for name in entries:
        full = os.path.join(path, name)
        try:
            if os.path.isdir(full):
                dirs.append({"name": name, "path": full})
            elif os.path.isfile(full):
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                files.append({"name": name, "path": full, "size": size})
            else:
                # broken symlink / special entry: skip
                error_count += 1
        except (PermissionError, OSError):
            error_count += 1
            continue

    return jsonify({
        "path": path,
        "parent": parent,
        "dirs": dirs,
        "files": files,
        "error_count": error_count,
    })


@app.route('/api/browse/paths')
def api_browse_paths():
    """Return quick-access paths for the file browser modal shortcuts."""
    return jsonify({
        "root": BROWSE_ROOT,
        "logs_dir": BROWSE_ROOT if os.path.isdir(BROWSE_ROOT) else None,
    })
