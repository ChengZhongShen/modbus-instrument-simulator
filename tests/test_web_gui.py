"""
Flask REST API tests using app.test_client() — no real HTTP server.

Tests status, params, errors, timeout, duration, standby, count,
and the file-browser sandbox endpoints.
"""
import os

import pytest
from instrument_sim import REG_ERROR1, REG_ERROR2, REG_ERROR3

from web_gui import BROWSE_ROOT


class TestStatusEndpoint:
    def test_api_status_json(self, flask_client):
        """GET /api/status -> JSON with active_count and instruments list."""
        client, sims = flask_client
        resp = client.get('/api/status')
        assert resp.status_code == 200
        data = resp.get_json()
        assert "active_count" in data
        assert "instruments" in data
        assert data["active_count"] == 3
        assert len(data["instruments"]) == 3

    def test_index_page(self, flask_client):
        """GET / -> 200, HTML contains the dashboard title."""
        client, _ = flask_client
        resp = client.get('/')
        assert resp.status_code == 200
        assert b"Modbus Instrument Simulator" in resp.data


class TestParamsEndpoint:
    def test_set_params(self, flask_client):
        """POST /api/instrument/1/params {"D01": 1.5} -> ok, sim.D01 updated."""
        client, sims = flask_client
        resp = client.post('/api/instrument/1/params',
                           json={"D01": 1.5},
                           content_type='application/json')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["ok"] is True
        assert sims[0].D01 == 1.5

    def test_invalid_instrument_number(self, flask_client):
        """Instrument number beyond 5 -> 400."""
        client, _ = flask_client
        resp = client.post('/api/instrument/6/params',
                           json={"D01": 1.5},
                           content_type='application/json')
        assert resp.status_code == 400

    def test_zero_instrument_number(self, flask_client):
        """Instrument number 0 -> 400."""
        client, _ = flask_client
        resp = client.post('/api/instrument/0/params',
                           json={"D01": 1.5},
                           content_type='application/json')
        assert resp.status_code == 400


class TestErrorsEndpoint:
    def test_set_errors(self, flask_client):
        """POST /api/instrument/1/errors {"error1": 1} -> ok, register 202 updated."""
        client, sims = flask_client
        resp = client.post('/api/instrument/1/errors',
                           json={"error1": 1},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].registers[REG_ERROR1] == 1

    def test_partial_error_update(self, flask_client):
        """Partial update (only error2) -> only register 203 changes."""
        client, sims = flask_client
        # Set error1 first
        sims[0].registers[REG_ERROR1] = 5
        resp = client.post('/api/instrument/1/errors',
                           json={"error2": 3},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].registers[REG_ERROR1] == 5  # unchanged
        assert sims[0].registers[REG_ERROR2] == 3  # changed


class TestTimeoutDurationStandby:
    def test_enable_timeout(self, flask_client):
        """Enable timeout via /api/instrument/1/timeout."""
        client, sims = flask_client
        resp = client.post('/api/instrument/1/timeout',
                           json={"enabled": True},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].timeout_enabled is True

    def test_disable_timeout(self, flask_client):
        """Disable timeout via /api/instrument/1/timeout."""
        client, sims = flask_client
        sims[0].timeout_enabled = True
        resp = client.post('/api/instrument/1/timeout',
                           json={"enabled": False},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].timeout_enabled is False

    def test_set_duration(self, flask_client):
        """Set duration via /api/instrument/1/duration."""
        client, sims = flask_client
        resp = client.post('/api/instrument/1/duration',
                           json={"duration": 30},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].cycle_duration == 30

    def test_duration_clamped_low(self, flask_client):
        """Duration clamped to [10, 600]."""
        client, sims = flask_client
        resp = client.post('/api/instrument/1/duration',
                           json={"duration": 5},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].cycle_duration == 10

    def test_duration_clamped_high(self, flask_client):
        """Duration clamped to 600 max."""
        client, sims = flask_client
        resp = client.post('/api/instrument/1/duration',
                           json={"duration": 9999},
                           content_type='application/json')
        assert resp.status_code == 200
        assert sims[0].cycle_duration == 600

    def test_force_standby(self, flask_client):
        """Force standby via /api/instrument/1/force_standby."""
        client, sims = flask_client
        # Start a cycle first
        from instrument_sim import REG_CALIB_CMD, CMD_ZERO_CAL, REG_STATUS, STATUS_ZERO_CAL
        sims[0].write_registers(REG_CALIB_CMD, [CMD_ZERO_CAL])
        import time
        time.sleep(0.1)
        assert sims[0].registers[REG_STATUS] == STATUS_ZERO_CAL

        resp = client.post('/api/instrument/1/force_standby',
                           content_type='application/json')
        assert resp.status_code == 200
        time.sleep(0.1)
        assert sims[0].registers[REG_STATUS] == 0


class TestCountEndpoint:
    def test_set_count(self, flask_client):
        """POST /api/count {"count": 4} -> active_count=4."""
        client, _ = flask_client
        resp = client.post('/api/count',
                           json={"count": 4},
                           content_type='application/json')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["active_count"] == 4

    def test_count_clamped_high(self, flask_client):
        """Count clamped to [1, 5]."""
        client, _ = flask_client
        resp = client.post('/api/count',
                           json={"count": 10},
                           content_type='application/json')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["active_count"] == 5

    def test_count_clamped_low(self, flask_client):
        """Count clamped to minimum 1."""
        client, _ = flask_client
        resp = client.post('/api/count',
                           json={"count": 0},
                           content_type='application/json')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["active_count"] == 1


class TestBrowseSandbox:
    def test_browse_default_root(self, flask_client):
        """GET /api/browse with no path -> lists the examples/logs sandbox root."""
        client, _ = flask_client
        resp = client.get('/api/browse')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["path"].lower().endswith(os.path.join('examples', 'logs'))
        assert data["parent"] is None  # sandbox root has no parent
        names = [f["name"] for f in data["files"]]
        assert "unit1-20260101.txt" in names

    def test_browse_outside_root_rejected(self, flask_client):
        """GET /api/browse with an absolute path outside the sandbox -> 403."""
        client, _ = flask_client
        outside = os.path.dirname(os.path.dirname(BROWSE_ROOT))  # repo root
        resp = client.get('/api/browse', query_string={"path": outside})
        assert resp.status_code == 403

    def test_browse_traversal_rejected(self, flask_client):
        """GET /api/browse with ../ traversal escaping the sandbox -> 403."""
        client, _ = flask_client
        resp = client.get('/api/browse', query_string={"path": os.path.join('..', '..', 'templates')})
        assert resp.status_code == 403

    def test_browse_paths_endpoint(self, flask_client):
        """GET /api/browse/paths -> exposes only the sandbox root."""
        client, _ = flask_client
        resp = client.get('/api/browse/paths')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["logs_dir"] == BROWSE_ROOT
        assert data["root"] == BROWSE_ROOT
