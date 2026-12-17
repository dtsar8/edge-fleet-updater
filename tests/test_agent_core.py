"""Behavioral unit tests for the device agent core (agent/core.py).

Runs with the repo's standard invocation (see Makefile target `test-agent`):

    python3 -m unittest tests.test_agent_core -v

Everything here is stdlib unittest; the agent core is imported from
``agent.core`` (it is being written in parallel and is NOT created here).
"""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make the repository root importable when the tests are invoked from an
# unexpected working directory (e.g. `python3 -m unittest tests.test_agent_core`).
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent.core import AgentConfig, AgentCore, CrashSimulation, PhaseError, SimulatedExecutor

SCHEMAS_DIR = REPO_ROOT / "docs" / "contracts" / "schemas"

DEFAULT_CORRELATION_ID = "123e4567-e89b-12d3-a456-426614174000"
ALT_CORRELATION_ID = "223e4567-e89b-12d3-a456-426614174001"


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------

class FakePublisher:
    """Duck-typed publisher double; records statuses and results."""

    def __init__(self):
        self.statuses = []
        self.results = []

    def publish_status(self, status):
        self.statuses.append(status)

    def publish_result(self, result):
        self.results.append(result)


def make_clock():
    """Stepping clock: successive datetimes starting 2026-12-16T10:00:00Z,
    each call returning the previous instant +1 second."""
    state = {"now": datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)}

    def clock():
        now = state["now"]
        state["now"] = now + timedelta(seconds=1)
        return now

    return clock


def make_installed_version_provider(initial="1.3.0"):
    """Installed-version provider stub; configurable per test via the box."""
    versions = [initial]

    def provider(pkg):
        return versions[0]

    return provider, versions


def make_disk_free_provider(free_bytes=1 << 30):
    """Disk free-bytes provider stub."""
    def provider(path):
        return free_bytes

    return provider


def make_executor(**kwargs):
    return SimulatedExecutor(delay_s=0.0, **kwargs)


def make_command(correlation_id=DEFAULT_CORRELATION_ID, device_id="edge-sim-01"):
    """Build a valid update-command payload (shape from
    docs/contracts/examples/update-command.valid.json)."""
    return {
        "schema_version": "1.0",
        "correlation_id": correlation_id,
        "device_id": device_id,
        "command": "update",
        "issued_at": "2026-12-16T10:00:00Z",
        "target": {
            "package": "edge-baseline",
            "version": "1.4.0",
            "architecture": "all",
            "source": {
                "type": "apt",
                "repository_url": "https://apt.example.internal/pool",
            },
            "deadline_at": "2026-12-20T00:00:00Z",
            "constraints": {
                "allow_reboot": True,
                "max_download_bytes": 1073741824,
            },
        },
    }


# ---------------------------------------------------------------------------
# Base test case with fresh tmpdir / publisher / executor / clock per test
# ---------------------------------------------------------------------------

class AgentCoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.state_path = self.tmp_path / "agent-state.json"
        self.publisher = FakePublisher()
        self.executor = make_executor()
        self.clock = make_clock()
        version_provider, version_box = make_installed_version_provider()
        self.version_provider = version_provider
        self.version_box = version_box
        self.disk_free_provider = make_disk_free_provider()

    def make_core(self, *, executor=None, version_provider=None, disk_free_provider=None,
                  clock=None, production_flag_path=None, device_id="edge-sim-01",
                  publisher=None):
        config = AgentConfig(
            device_id=device_id,
            state_path=self.state_path,
            schemas_dir=SCHEMAS_DIR,
            supported_major=1,
            min_free_bytes=52_428_800,
            production_flag_path=production_flag_path,
        )
        return AgentCore(
            config,
            publisher if publisher is not None else self.publisher,
            executor=self.executor if executor is None else executor,
            installed_version_provider=self.version_provider if version_provider is None else version_provider,
            disk_free_bytes_provider=self.disk_free_provider if disk_free_provider is None else disk_free_provider,
            clock=self.clock if clock is None else clock,
        )

    def assert_rejected(self, cmd, error_code):
        """Assert the command was rejected: Rejected status + one rejected
        result carrying the given error_code for cmd's correlation_id."""
        self.assertEqual(len(self.publisher.results), 1)
        result = self.publisher.results[0]
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result["error_code"], error_code)
        self.assertEqual(result["correlation_id"], cmd["correlation_id"])
        states = [status["state"] for status in self.publisher.statuses]
        self.assertIn("Rejected", states)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestHappyPath(AgentCoreTestCase):
    def test_happy_path_done(self):
        core = self.make_core()
        cmd = make_command()
        core.handle_command(cmd)

        states = [status["state"] for status in self.publisher.statuses]
        self.assertEqual(states, ["Accepted", "Downloading", "Installing", "Verifying", "Done"])

        self.assertEqual(self.executor.calls, {"download": 1, "install": 1, "verify": 1})

        self.assertEqual(len(self.publisher.results), 1)
        result = self.publisher.results[0]
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["from_version"], "1.3.0")
        self.assertEqual(result["to_version"], "1.4.0")
        self.assertEqual(result["correlation_id"], cmd["correlation_id"])
        # duration is clock-step dependent; only presence / non-negativity is contractual
        self.assertIn("duration_s", result)
        self.assertGreaterEqual(result["duration_s"], 0)


class TestDuplicateHandling(AgentCoreTestCase):
    def test_duplicate_after_done_does_not_rerun(self):
        core = self.make_core()
        cmd = make_command()
        core.handle_command(cmd)
        core.handle_command(cmd)

        # duplicate must not re-run any executor phase
        self.assertEqual(self.executor.calls, {"download": 1, "install": 1, "verify": 1})

        # two results published (original + cached republish), both succeeded
        self.assertEqual(len(self.publisher.results), 2)
        for result in self.publisher.results:
            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(result["correlation_id"], cmd["correlation_id"])
        self.assertEqual(self.publisher.results[0], self.publisher.results[1])

        # statuses end Done
        self.assertEqual(self.publisher.statuses[-1]["state"], "Done")

    def test_duplicate_while_active_republishes_status_only(self):
        executor = SimulatedExecutor(delay_s=0.0, crash_at="install")
        core = self.make_core(executor=executor)
        cmd = make_command()
        with self.assertRaises(CrashSimulation):
            core.handle_command(cmd)

        # same payload again: dedup must kick in before executing
        core.handle_command(cmd)

        # no new executor calls (install still 1, verify still 0)
        self.assertEqual(executor.calls, {"download": 1, "install": 1, "verify": 0})
        # no result yet (operation is still in flight)
        self.assertEqual(self.publisher.results, [])
        states = [status["state"] for status in self.publisher.statuses]
        # the only new thing is a republished status with state Installing
        self.assertIn("Installing", states)
        self.assertEqual(states[-1], "Installing")


class TestPrecheckRejections(AgentCoreTestCase):
    def test_invalid_schema_rejected(self):
        core = self.make_core()
        cmd = make_command()
        del cmd["target"]
        core.handle_command(cmd)
        self.assert_rejected(cmd, "PRECHECK_FAILED")
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})

    def test_unsupported_schema_major_rejected(self):
        core = self.make_core()
        cmd = make_command()
        cmd["schema_version"] = "2.0"
        core.handle_command(cmd)
        self.assert_rejected(cmd, "PRECHECK_FAILED")
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})

    def test_no_disk_space_rejected(self):
        disk_free = make_disk_free_provider(0)
        core = self.make_core(disk_free_provider=disk_free)
        cmd = make_command()
        core.handle_command(cmd)
        self.assert_rejected(cmd, "PRECHECK_FAILED")
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})

    def test_deadline_passed_rejected(self):
        core = self.make_core()
        cmd = make_command()
        cmd["target"]["deadline_at"] = "2026-12-16T09:00:00Z"
        core.handle_command(cmd)
        self.assert_rejected(cmd, "DEADLINE_EXCEEDED")
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})

    def test_already_on_target_rejected(self):
        version_provider, version_box = make_installed_version_provider()
        version_box[0] = "1.4.0"
        core = self.make_core(version_provider=version_provider)
        cmd = make_command()
        core.handle_command(cmd)
        self.assert_rejected(cmd, "PRECHECK_FAILED")
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})

    def test_production_flag_rejected(self):
        flag_path = self.tmp_path / "production.flag"
        flag_path.write_text("1")
        core = self.make_core(production_flag_path=flag_path)
        cmd = make_command()
        core.handle_command(cmd)
        self.assert_rejected(cmd, "PRECHECK_FAILED")
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})


class TestSingleFlight(AgentCoreTestCase):
    def test_single_flight_rejects_other_correlation(self):
        executor = SimulatedExecutor(delay_s=0.0, crash_at="download")
        core = self.make_core(executor=executor)
        cmd1 = make_command()
        with self.assertRaises(CrashSimulation):
            core.handle_command(cmd1)

        cmd2 = make_command(correlation_id=ALT_CORRELATION_ID)
        core.handle_command(cmd2)

        # no new executor calls (only the first command's download ran)
        self.assertEqual(executor.calls, {"download": 1, "install": 0, "verify": 0})
        # rejected result is published for the NEW correlation
        self.assertEqual(len(self.publisher.results), 1)
        result = self.publisher.results[0]
        self.assertEqual(result["correlation_id"], cmd2["correlation_id"])
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result["error_code"], "PRECHECK_FAILED")


class TestReconcile(AgentCoreTestCase):
    def test_reboot_reconcile_completes_after_crash(self):
        executor1 = SimulatedExecutor(delay_s=0.0, crash_at="install")
        core1 = self.make_core(executor=executor1)
        cmd = make_command()
        with self.assertRaises(CrashSimulation):
            core1.handle_command(cmd)

        # new core, same state path, fresh publisher, executor without crash
        executor2 = SimulatedExecutor(delay_s=0.0)
        publisher2 = FakePublisher()
        core2 = self.make_core(executor=executor2, publisher=publisher2)
        core2.startup_reconcile()

        # first status is the republished persisted Installing state
        self.assertTrue(len(publisher2.statuses) >= 1)
        first = publisher2.statuses[0]
        self.assertEqual(first["state"], "Installing")
        self.assertEqual(first["correlation_id"], cmd["correlation_id"])
        # eventually Done
        self.assertEqual(publisher2.statuses[-1]["state"], "Done")

        # one result, succeeded, with the ORIGINAL correlation_id
        self.assertEqual(len(publisher2.results), 1)
        result = publisher2.results[0]
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["correlation_id"], cmd["correlation_id"])
        self.assertGreaterEqual(executor2.calls["verify"], 1)


class TestFailures(AgentCoreTestCase):
    def test_verify_failure_rolls_back(self):
        executor = SimulatedExecutor(delay_s=0.0, fail_at="verify")
        core = self.make_core(executor=executor)
        cmd = make_command()
        core.handle_command(cmd)

        states = [status["state"] for status in self.publisher.statuses]
        self.assertIn("RolledBack", states)

        self.assertEqual(len(self.publisher.results), 1)
        result = self.publisher.results[0]
        self.assertEqual(result["outcome"], "rolled_back")
        self.assertEqual(result["error_code"], "VERIFY_FAILED")
        self.assertEqual(result["correlation_id"], cmd["correlation_id"])

    def test_download_failure_no_rollback(self):
        executor = SimulatedExecutor(delay_s=0.0, fail_at="download")
        core = self.make_core(executor=executor)
        cmd = make_command()
        core.handle_command(cmd)

        states = [status["state"] for status in self.publisher.statuses]
        self.assertIn("Failed", states)
        self.assertNotIn("RolledBack", states)

        self.assertEqual(len(self.publisher.results), 1)
        result = self.publisher.results[0]
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["error_code"], "DOWNLOAD_FAILED")
        self.assertEqual(result["correlation_id"], cmd["correlation_id"])


class TestHandleRaw(AgentCoreTestCase):
    def test_handle_raw_garbage_ignored(self):
        core = self.make_core()
        core.handle_raw(b"not json")
        core.handle_raw(b'{"foo": 1}')
        self.assertEqual(self.publisher.statuses, [])
        self.assertEqual(self.publisher.results, [])
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})


class TestStartup(AgentCoreTestCase):
    def test_startup_birth_idle_when_no_state(self):
        core = self.make_core()
        core.startup_reconcile()
        self.assertEqual(len(self.publisher.statuses), 1)
        status = self.publisher.statuses[0]
        self.assertEqual(status["state"], "Idle")
        self.assertIsNone(status["correlation_id"])


class TestDeviceMismatch(AgentCoreTestCase):
    def test_wrong_device_ignored(self):
        core = self.make_core()
        cmd = make_command(device_id="other-device-01")
        core.handle_command(cmd)
        self.assertEqual(self.publisher.statuses, [])
        self.assertEqual(self.publisher.results, [])
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})


class TestDeadlineRecheck(AgentCoreTestCase):
    def test_deadline_passing_during_download_rejects_before_install(self):
        # deadline_at is an absolute end-to-end bound: if a slow download
        # crosses it, install must never start (state machine:
        # Downloading -> Rejected on deadline passed before install).
        from datetime import datetime, timedelta, timezone

        now = [datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)]

        class SlowDownloadExecutor(SimulatedExecutor):
            def download(self, cmd):
                super().download(cmd)
                now[0] = now[0] + timedelta(days=10)  # crosses 2026-12-20 deadline

        executor = SlowDownloadExecutor(delay_s=0.0)
        core = self.make_core(executor=executor, clock=lambda: now[0])
        cmd = make_command()  # deadline_at 2026-12-20T00:00:00Z
        core.handle_command(cmd)

        self.assertEqual(len(self.publisher.results), 1)
        result = self.publisher.results[0]
        self.assertEqual(result["outcome"], "rejected")
        self.assertEqual(result["error_code"], "DEADLINE_EXCEEDED")
        self.assertEqual(executor.calls["install"], 0)
        states = [s["state"] for s in self.publisher.statuses]
        self.assertIn("Downloading", states)
        self.assertEqual(states[-1], "Rejected")
        self.assertNotIn("Installing", states)


class TestRejectedIdempotency(AgentCoreTestCase):
    def test_rejected_duplicate_is_cached_not_reevaluated(self):
        # First delivery: no disk space -> rejected. Second delivery of the
        # SAME correlation after disk space becomes available must still
        # return the cached rejection (idempotency), not flip to executed.
        disk_box = [0]
        core = self.make_core(disk_free_provider=lambda path: disk_box[0])
        cmd = make_command()
        core.handle_command(cmd)
        self.assert_rejected(cmd, "PRECHECK_FAILED")

        disk_box[0] = 1 << 30  # plenty of space now
        core.handle_command(cmd)

        self.assertEqual(len(self.publisher.results), 2)
        self.assertEqual(self.publisher.results[1]["outcome"], "rejected")
        self.assertEqual(self.publisher.results[1]["error_code"], "PRECHECK_FAILED")
        self.assertEqual(self.publisher.results[1]["correlation_id"], cmd["correlation_id"])
        self.assertEqual(self.executor.calls, {"download": 0, "install": 0, "verify": 0})


class TestDefaultSchemasDir(AgentCoreTestCase):
    def test_config_without_schemas_dir_uses_default_and_validates(self):
        # Regression: agent/main.py used to pass schemas_dir=None, which
        # overrode the dataclass default and crashed on first schema load.
        config = AgentConfig(
            device_id="edge-sim-01",
            state_path=self.state_path,
            min_free_bytes=52_428_800,
        )
        core = AgentCore(
            config,
            self.publisher,
            executor=self.executor,
            installed_version_provider=self.version_provider,
            disk_free_bytes_provider=self.disk_free_provider,
            clock=self.clock,
        )
        core.startup_reconcile()
        self.assertEqual(len(self.publisher.statuses), 1)
        self.assertEqual(self.publisher.statuses[0]["state"], "Idle")

        # Explicit None must also fall back to the default, not crash.
        config_none = AgentConfig(
            device_id="edge-sim-01",
            state_path=self.tmp_path / "state2.json",
            schemas_dir=None,
            min_free_bytes=52_428_800,
        )
        core_none = AgentCore(
            config_none,
            self.publisher,
            executor=self.executor,
            installed_version_provider=self.version_provider,
            disk_free_bytes_provider=self.disk_free_provider,
            clock=self.clock,
        )
        core_none.startup_reconcile()
        self.assertEqual(len(self.publisher.statuses), 2)


if __name__ == "__main__":
    unittest.main()
