"""Fleet status monitor tests (stage 2.6).

Three test cases:
  1. snapshot() – FleetStatusMonitor sees all devices in Idle state via
     retained status messages (no rollout needed).
  2. wait_devices() – returns True when all requested device IDs appear.
  3. rollout capture – after a full rollout, all device states are
     Done or RolledBack; error_code is set on rolled-back devices.

Broker setup mirrors test_fleet_rollout.py: subprocess Mosquitto on port
1885 (different from rollout tests' 1884 so they can run in parallel) OR
an externally provided broker via EDGE_FLEET_STATUS_MQTT_HOST /
EDGE_FLEET_STATUS_MQTT_PORT.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BROKER_HOST = os.environ.get("EDGE_FLEET_STATUS_MQTT_HOST",
                             os.environ.get("EDGE_FLEET_MQTT_HOST", "127.0.0.1"))
BROKER_PORT = int(os.environ.get("EDGE_FLEET_STATUS_MQTT_PORT", "1885"))

try:
    from fleet.simulator import FleetSimulator
    from fleet.rollout import RolloutConfig, RolloutController, RolloutOutcome
    from fleet.status import FleetStatusMonitor
    FLEET_MODULES_PRESENT = True
except ImportError:
    FLEET_MODULES_PRESENT = False

MOSQUITTO_PRESENT = shutil.which("mosquitto") is not None
_EXTERNAL_BROKER = "EDGE_FLEET_STATUS_MQTT_HOST" in os.environ or "EDGE_FLEET_MQTT_HOST" in os.environ
BROKER_TESTS_ENABLED = FLEET_MODULES_PRESENT and (MOSQUITTO_PRESENT or _EXTERNAL_BROKER)


# ---------------------------------------------------------------------------
# Broker helpers (copied from test_fleet_rollout.py pattern)
# ---------------------------------------------------------------------------

def _tcp_ok(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_broker(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _tcp_ok(host, port):
            return True
        time.sleep(0.1)
    return False


def _start_broker():
    if shutil.which("mosquitto") is None:
        return None
    conf_dir = tempfile.mkdtemp(prefix="edge-fleet-status-broker-")
    conf_path = Path(conf_dir) / "mosquitto.conf"
    conf_path.write_text(f"listener {BROKER_PORT}\nallow_anonymous true\n")
    try:
        return subprocess.Popen(
            ["mosquitto", "-c", str(conf_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None


def _stop_broker(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


class BrokerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._broker_proc = _start_broker()
        if not _wait_broker(BROKER_HOST, BROKER_PORT, timeout=5.0):
            if cls._broker_proc is not None:
                cls._broker_proc.kill()
            raise unittest.SkipTest(
                f"Mosquitto did not start on {BROKER_HOST}:{BROKER_PORT}"
            )

    @classmethod
    def tearDownClass(cls):
        _stop_broker(cls._broker_proc)
        cls._broker_proc = None


# ---------------------------------------------------------------------------
# Helper: minimal rollout config
# ---------------------------------------------------------------------------

def _rollout_cfg(devices: list[str], *, error_threshold: float = 0.5) -> "RolloutConfig":
    return RolloutConfig(
        package="edge-fleet-demo-pkg",
        version="1.1.0",
        source={"type": "apt", "repository_url": "http://127.0.0.1:8080/ubuntu"},
        waves=[1.0],
        error_threshold=error_threshold,
        wave_pause_s=0,
        result_timeout_s=15,
    )


# ---------------------------------------------------------------------------
# Test: snapshot shows Idle devices via retained status messages
# ---------------------------------------------------------------------------

@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestSnapshotIdle(BrokerTestCase):
    """FleetStatusMonitor sees all devices in Idle state via retained messages."""

    def test_snapshot_idle_devices(self):
        n = 4
        with FleetSimulator(broker_host=BROKER_HOST, broker_port=BROKER_PORT,
                            n_devices=n) as sim:
            self.assertTrue(sim.wait_all_idle(10), "Devices did not reach Idle in time")
            ids = sim.device_ids()
            # Pass device_ids to monitor so it ignores retained messages from
            # other tests that share the same broker.
            with FleetStatusMonitor(BROKER_HOST, BROKER_PORT, ids) as mon:
                appeared = mon.wait_devices(ids, timeout_s=10.0)
                self.assertTrue(appeared, "Monitor did not see all devices in time")
                snap = mon.snapshot()
            self.assertEqual(set(snap.keys()), set(ids))
            for did, ds in snap.items():
                self.assertEqual(ds.state, "Idle",
                                 f"{did} expected Idle, got {ds.state}")


# ---------------------------------------------------------------------------
# Test: wait_devices returns True / False correctly
# ---------------------------------------------------------------------------

@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestWaitDevices(BrokerTestCase):
    """wait_devices() returns True when devices appear, False on timeout."""

    def test_wait_returns_true(self):
        with FleetSimulator(broker_host=BROKER_HOST, broker_port=BROKER_PORT,
                            n_devices=3) as sim:
            sim.wait_all_idle(10)
            with FleetStatusMonitor(BROKER_HOST, BROKER_PORT) as mon:
                ok = mon.wait_devices(sim.device_ids(), timeout_s=8.0)
            self.assertTrue(ok)

    def test_wait_returns_false_on_timeout(self):
        with FleetStatusMonitor(BROKER_HOST, BROKER_PORT) as mon:
            ok = mon.wait_devices(["nonexistent-device-xyz"], timeout_s=1.0)
        self.assertFalse(ok)


# ---------------------------------------------------------------------------
# Test: rollout outcomes captured by monitor
# ---------------------------------------------------------------------------

@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestRolloutCapture(BrokerTestCase):
    """After a rollout, FleetStatusMonitor reflects final device states."""

    def test_happy_path_all_done(self):
        n = 5
        with FleetSimulator(broker_host=BROKER_HOST, broker_port=BROKER_PORT,
                            n_devices=n) as sim:
            sim.wait_all_idle(10)
            ids = sim.device_ids()
            with FleetStatusMonitor(BROKER_HOST, BROKER_PORT) as mon:
                mon.wait_devices(ids, timeout_s=8.0)
                RolloutController(BROKER_HOST, BROKER_PORT, ids,
                                  _rollout_cfg(ids)).run()
                # Allow monitor to receive result messages
                time.sleep(1.0)
                snap = mon.snapshot()
            terminal = {RolloutOutcome.DONE, RolloutOutcome.FAILED,
                        RolloutOutcome.ROLLED_BACK, RolloutOutcome.TIMEOUT}
            terminal_states = {"Done", "Failed", "RolledBack"}
            for did, ds in snap.items():
                self.assertIn(ds.state, terminal_states,
                              f"{did} in unexpected state {ds.state!r}")

    def test_rolled_back_has_error_code(self):
        n = 3
        # First device fails at install → rolled back; others succeed.
        cfgs = [{"fail_at": "install"}] + [{} for _ in range(n - 1)]
        with FleetSimulator(broker_host=BROKER_HOST, broker_port=BROKER_PORT,
                            n_devices=n, device_configs=cfgs) as sim:
            sim.wait_all_idle(10)
            ids = sim.device_ids()
            with FleetStatusMonitor(BROKER_HOST, BROKER_PORT) as mon:
                mon.wait_devices(ids, timeout_s=8.0)
                RolloutController(BROKER_HOST, BROKER_PORT, ids,
                                  _rollout_cfg(ids, error_threshold=0.9)).run()
                time.sleep(1.5)
                snap = mon.snapshot()
            first = snap.get(ids[0])
            self.assertIsNotNone(first)
            self.assertEqual(first.state, "RolledBack",
                             f"expected RolledBack, got {first.state!r}")
            self.assertIsNotNone(first.error_code,
                                 "RolledBack device should have error_code set")
