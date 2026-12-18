"""Fleet operator tests (stage 2.7).

Operator = FleetStatusMonitor + RolloutController combined:
  - happy path: FleetSimulator fleet, FleetOperator(live_print=False)
    runs the rollout; result.success must be True and all tracked
    devices must be Done in the final status snapshot.
  - device filter: FleetOperator given a subset of device ids; the
    monitor must only track those devices.
  - CLI parse unit tests (no broker): _parse_devices_arg and
    _build_arg_parser defaults.

Broker setup mirrors test_fleet_status.py: subprocess Mosquitto on
port 1886 (distinct from rollout tests' 1884 and status tests' 1885)
OR an externally provided broker via EDGE_FLEET_OPERATOR_MQTT_HOST /
EDGE_FLEET_OPERATOR_MQTT_PORT.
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

BROKER_HOST = os.environ.get("EDGE_FLEET_OPERATOR_MQTT_HOST",
                             os.environ.get("EDGE_FLEET_MQTT_HOST", "127.0.0.1"))
BROKER_PORT = int(os.environ.get("EDGE_FLEET_OPERATOR_MQTT_PORT",
                                 os.environ.get("EDGE_FLEET_MQTT_PORT", "1886")))

try:
    from fleet.simulator import FleetSimulator
    from fleet.rollout import RolloutConfig
    from fleet.operator import FleetOperator, _parse_devices_arg, _build_arg_parser
    FLEET_MODULES_PRESENT = True
except ImportError:
    FLEET_MODULES_PRESENT = False

MOSQUITTO_PRESENT = shutil.which("mosquitto") is not None
_EXTERNAL_BROKER = ("EDGE_FLEET_OPERATOR_MQTT_HOST" in os.environ
                    or "EDGE_FLEET_MQTT_HOST" in os.environ)
BROKER_TESTS_ENABLED = FLEET_MODULES_PRESENT and (MOSQUITTO_PRESENT or _EXTERNAL_BROKER)


# ---------------------------------------------------------------------------
# Broker helpers (copied from test_fleet_status.py pattern)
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
    conf_dir = tempfile.mkdtemp(prefix="edge-fleet-operator-broker-")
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

def _rollout_cfg() -> "RolloutConfig":
    return RolloutConfig(
        package="edge-fleet-demo-pkg",
        version="1.1.0",
        source={"type": "apt", "repository_url": "http://127.0.0.1:8080/ubuntu"},
        waves=[1.0],
        error_threshold=0.5,
        wave_pause_s=0,
        result_timeout_s=15,
    )


# ---------------------------------------------------------------------------
# Test: operator happy path (monitor + rollout, all devices Done)
# ---------------------------------------------------------------------------

@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestOperatorHappyPath(BrokerTestCase):
    """FleetOperator runs a staged rollout over a simulated fleet."""

    def test_operator_happy_path(self):
        n = 3
        with FleetSimulator(broker_host=BROKER_HOST, broker_port=BROKER_PORT,
                            n_devices=n) as sim:
            self.assertTrue(sim.wait_all_idle(10), "Devices did not reach Idle in time")
            ids = sim.device_ids()
            op = FleetOperator(BROKER_HOST, BROKER_PORT, ids, _rollout_cfg(),
                                live_print=False)
            result = op.run()
        self.assertTrue(result.success, "operator result.success must be True")
        self.assertEqual(set(result.final_status.keys()), set(ids))
        for did, ds in result.final_status.items():
            self.assertEqual(ds.state, "Done",
                             f"{did} expected Done, got {ds.state!r}")


# ---------------------------------------------------------------------------
# Test: operator device filter (subset of device ids)
# ---------------------------------------------------------------------------

@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestOperatorDeviceFilter(BrokerTestCase):
    """FleetOperator with a subset of device ids tracks only those."""

    def test_operator_device_filter(self):
        n = 2
        with FleetSimulator(broker_host=BROKER_HOST, broker_port=BROKER_PORT,
                            n_devices=n) as sim:
            self.assertTrue(sim.wait_all_idle(10), "Devices did not reach Idle in time")
            ids = sim.device_ids()
            op = FleetOperator(BROKER_HOST, BROKER_PORT, [ids[0]], _rollout_cfg(),
                                live_print=False)
            result = op.run()
        self.assertEqual(set(result.final_status.keys()), {ids[0]},
                         "monitor must only track the requested device")
        self.assertTrue(result.success, "operator result.success must be True")
        ds = result.final_status[ids[0]]
        self.assertEqual(ds.state, "Done", f"expected Done, got {ds.state!r}")


# ---------------------------------------------------------------------------
# Test: CLI parse helpers (no broker)
# ---------------------------------------------------------------------------

@unittest.skipUnless(FLEET_MODULES_PRESENT, "fleet modules not importable")
class TestOperatorCliParse(unittest.TestCase):
    def test_parse_devices_comma(self):
        self.assertEqual(_parse_devices_arg("a,b,c"), ["a", "b", "c"])

    def test_parse_devices_at_file(self):
        import tempfile as _tf
        with _tf.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("edge-sim-00\nedge-sim-01\n")
            path = f.name
        try:
            self.assertEqual(_parse_devices_arg(f"@{path}"), ["edge-sim-00", "edge-sim-01"])
        finally:
            os.unlink(path)

    def test_arg_parser_defaults(self):
        p = _build_arg_parser()
        args = p.parse_args(["--package", "p", "--version", "1.0.0",
                              "--source-url", "http://x/ubuntu",
                              "--devices", "d1,d2"])
        self.assertEqual(args.broker, "127.0.0.1")
        self.assertEqual(args.port, 1883)
        self.assertEqual(args.source_type, "apt")
        self.assertEqual(args.waves, "1.0")
        self.assertEqual(args.error_threshold, 0.3)
        self.assertEqual(args.result_timeout, 60)
        self.assertEqual(args.refresh, 2.0)
        self.assertFalse(args.no_live)


if __name__ == "__main__":
    unittest.main()
