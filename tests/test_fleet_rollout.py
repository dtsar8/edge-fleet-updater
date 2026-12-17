"""Staged rollout tests (stage 2.5): happy path, error-threshold stop,
and the wave-split helper unit test.

Broker handling follows tests/mqtt_integration.py's convention: by default
the test starts its own Mosquitto via subprocess on port 1884 (tests/mosquitto.conf
binds 1883; the test writes its own conf bound to 1884 so it does not collide
with a broker already running on 1883). Set EDGE_FLEET_MQTT_HOST /
EDGE_FLEET_MQTT_PORT to reuse an externally provided broker (the
scripts/test-fleet-rollout.sh path uses a Mosquitto container).

Env: EDGE_FLEET_MQTT_HOST (default 127.0.0.1), EDGE_FLEET_MQTT_PORT (default 1884).
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

BROKER_HOST = os.environ.get("EDGE_FLEET_MQTT_HOST", "127.0.0.1")
BROKER_PORT = int(os.environ.get("EDGE_FLEET_MQTT_PORT", "1884"))

try:
    from fleet.simulator import FleetSimulator
    from fleet.rollout import RolloutConfig, RolloutController, RolloutOutcome
    FLEET_MODULES_PRESENT = True
except ImportError:
    FLEET_MODULES_PRESENT = False

MOSQUITTO_PRESENT = shutil.which("mosquitto") is not None
# Broker-dependent tests run when fleet modules are importable AND either:
# - a mosquitto binary is available to start a local broker, OR
# - EDGE_FLEET_MQTT_HOST is explicitly set (external broker provided, e.g. via
#   the Docker network in scripts/test-fleet-rollout.sh; no binary needed).
_EXTERNAL_BROKER = "EDGE_FLEET_MQTT_HOST" in os.environ
BROKER_TESTS_ENABLED = FLEET_MODULES_PRESENT and (MOSQUITTO_PRESENT or _EXTERNAL_BROKER)


# ---------------------------------------------------------------------------
# Helpers: device ids / broker management / rollout config
# ---------------------------------------------------------------------------

def device_ids(n: int = 10) -> list:
    """Deterministic device ids, matching FleetSimulator's scheme."""
    return [f"edge-sim-{i:02d}" for i in range(n)]


def future_deadline(hours: int = 1) -> str:
    dt = datetime.now(timezone.utc) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_rollout_config(**overrides) -> "RolloutConfig":
    if not FLEET_MODULES_PRESENT:
        raise unittest.SkipTest("fleet.rollout is not importable")
    params = dict(
        package="edge-fleet-demo-pkg",
        version="1.1.0",
        architecture="all",
        # The update-command schema requires repository_url for apt sources
        # (docs/contracts/schemas/update-command.schema.json), so the apt
        # source must carry one even though nothing is downloaded here.
        source={"type": "apt", "repository_url": "http://127.0.0.1:8080/ubuntu"},
        deadline_at=future_deadline(),
        waves=[0.5, 1.0],
        error_threshold=0.5,
        wave_pause_s=0.5,
        result_timeout_s=30.0,
    )
    params.update(overrides)
    return RolloutConfig(**params)


def run_rollout(device_ids_list, config):
    if not FLEET_MODULES_PRESENT:
        raise unittest.SkipTest("fleet.rollout is not importable")
    controller = RolloutController(BROKER_HOST, BROKER_PORT, list(device_ids_list), config)
    return controller.run()


# ---------------------------------------------------------------------------
# Broker management (Mosquitto on BROKER_PORT, started via subprocess)
# ---------------------------------------------------------------------------

def _tcp_connect(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_for_broker(host: str, port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _tcp_connect(host, port):
            return True
        time.sleep(0.1)
    return False


def _start_broker_subprocess():
    """Start mosquitto via subprocess, if the binary exists.

    tests/mosquitto.conf binds 1883; we bind the test port (1884 by
    default) via a generated conf so we do not collide with a broker
    already running on 1883.
    """
    if shutil.which("mosquitto") is None:
        return None
    conf_dir = tempfile.mkdtemp(prefix="edge-fleet-rollout-broker-")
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


def start_broker():
    proc = _start_broker_subprocess()
    if not _wait_for_broker(BROKER_HOST, BROKER_PORT, timeout=5.0):
        if proc is not None:
            proc.kill()
        raise RuntimeError(
            f"Mosquitto broker did not start on {BROKER_HOST}:{BROKER_PORT}"
        )
    return proc


def stop_broker(proc) -> None:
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
    """Base class: a real Mosquitto broker on BROKER_PORT."""

    @classmethod
    def setUpClass(cls):
        cls._broker_proc = start_broker()

    @classmethod
    def tearDownClass(cls):
        stop_broker(getattr(cls, "_broker_proc", None))


# ---------------------------------------------------------------------------
# FleetSimulator per-test lifecycle
# ---------------------------------------------------------------------------

class FleetSimTestCase(unittest.TestCase):
    """Per-test FleetSimulator (started in setUp, stopped via addCleanup)."""

    n_devices = 10

    def setUp(self):
        self.device_ids = device_ids(self.n_devices)
        self.sim = FleetSimulator(
            broker_host=BROKER_HOST,
            broker_port=BROKER_PORT,
            n_devices=self.n_devices,
            device_configs=self.make_device_configs(),
        )
        self.addCleanup(self._stop_sim, self.sim)
        try:
            self.sim.__enter__()
        except Exception as exc:
            raise RuntimeError(f"FleetSimulator failed to start: {exc}") from exc
        if not self.sim.wait_all_idle(timeout_s=20):
            self.fail("simulated devices did not all become idle in time")

    def make_device_configs(self):
        return [{"delay_s": 0.0} for _ in range(self.n_devices)]

    def _stop_sim(self, sim) -> None:
        try:
            sim.__exit__(None, None, None)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestRolloutHappyPath(BrokerTestCase, FleetSimTestCase):
    """10 devices, all succeed."""

    def test_all_devices_done(self):
        config = make_rollout_config(waves=[0.5, 1.0], error_threshold=0.5,
                                     wave_pause_s=0.5, result_timeout_s=30.0)
        report = run_rollout(self.device_ids, config)

        self.assertFalse(report.stopped_early)
        self.assertEqual(report.summary["done"], 10)
        self.assertEqual(report.summary.get("failed", 0), 0)
        for wave in report.waves:
            self.assertEqual(0.0, wave.error_rate)
        # every device got a result and every result is DONE
        total = sum(len(w.results) for w in report.waves)
        self.assertEqual(total, 10)
        for wave in report.waves:
            for r in wave.results:
                self.assertEqual(r.outcome, RolloutOutcome.DONE)


@unittest.skipUnless(BROKER_TESTS_ENABLED, "fleet modules or mosquitto binary not available")
class TestRolloutStopsOnErrorThreshold(BrokerTestCase, FleetSimTestCase):
    """10 devices, first 4 fail at the install phase."""

    def make_device_configs(self):
        cfgs = []
        for i in range(self.n_devices):
            cfg = {"delay_s": 0.0}
            if i < 4:
                cfg["fail_at"] = "install"
            cfgs.append(cfg)
        return cfgs

    def test_stops_on_error_threshold(self):
        # Wave fractions [0.1, 0.5, 1.0] over 10 devices give wave 0 =
        # [edge-sim-00] (the first failing device), so its error_rate is
        # 1.0 > 0.30 -> the rollout stops and the next wave is skipped.
        config = make_rollout_config(waves=[0.1, 0.5, 1.0], error_threshold=0.30,
                                     wave_pause_s=0.5, result_timeout_s=30.0)
        report = run_rollout(self.device_ids, config)

        self.assertTrue(report.stopped_early)
        self.assertTrue(any(bool(getattr(w, "stopped_next_wave", False)) for w in report.waves))
        # Not all 10 devices received commands: the waves after the first
        # (failing) one were never started.
        self.assertGreater(report.summary.get("pending", 0), 0)
        real_results = [r for w in report.waves for r in w.results
                        if r.outcome != RolloutOutcome.PENDING]
        self.assertLess(len(real_results), len(self.device_ids))


class TestWaveSplit(unittest.TestCase):
    """Wave-split math (unit, no broker).

    The wave-split helper is expected at fleet.rollout._split_waves; when
    the parallel implementation does not expose it, this test skips.
    Documented expectation: counts are computed with math.ceil on the
    cumulative fractions (min 1 device per wave); for 20 devices and
    waves [0.1, 0.5, 1.0] the groups are [0:2], [2:10], [10:20].
    """

    def test_split_waves(self):
        try:
            from fleet.rollout import _split_waves
        except ImportError:
            self.skipTest("fleet.rollout is not importable")
        ids = device_ids(20)
        waves = [0.1, 0.5, 1.0]
        groups = _split_waves(ids, waves)
        expected = [ids[0:2], ids[2:10], ids[10:20]]
        self.assertEqual([list(g) for g in groups], expected)


if __name__ == "__main__":
    unittest.main()
