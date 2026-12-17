#!/usr/bin/env python3
"""Unit tests for agent.real_executor.AptExecutor with a scripted fake runner.

Covers the stage-2.4 review findings:
- rollback-to-absent (fresh install) must NOT run the post-rollback health
  check (it asserts the target service is healthy; after a remove there is
  deliberately no such service) — a successful remove-rollback is RolledBack,
  not ROLLBACK_FAILED.
- deb822 source injection via a crafted repository_url / apt_suites value
  containing newlines is refused before anything is written.
- downgrade rollback DOES run the health check and fails as ROLLBACK_FAILED
  when the restored version is still unhealthy.
"""
import subprocess
import unittest

from agent.core import PhaseError
from agent.real_executor import AptExecutor


class Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """Scripted runner: records argv, answers by substring rules."""

    def __init__(self, *, dpkg_version="1.0.0", health_rc=0, apt_rc=0):
        self.calls: list[list[str]] = []
        self.inputs: list = []
        self.dpkg_version = dpkg_version  # None => package absent (dpkg-query rc=1)
        self.health_rc = health_rc
        self.apt_rc = apt_rc

    def __call__(self, argv, timeout, input_text, cwd):
        self.calls.append(list(argv))
        self.inputs.append(input_text)
        joined = " ".join(argv)
        if "dpkg-query" in joined:
            if self.dpkg_version is None:
                return Proc(1, "", "no packages found")
            return Proc(0, self.dpkg_version + "\n", "")
        if "/bin/bash" in argv:
            return Proc(self.health_rc, "", "unhealthy" if self.health_rc else "")
        if "apt-get" in joined:
            return Proc(self.apt_rc, "", "apt failed" if self.apt_rc else "")
        if "tee" in joined:
            return Proc(0, "", "")
        return Proc(0, "", "")

    def called(self, needle: str) -> bool:
        return any(needle in " ".join(c) for c in self.calls)

    def health_called(self) -> bool:
        return any("/bin/bash" in c for c in self.calls)


def cmd(**target_overrides):
    target = {
        "package": "edge-fleet-demo-pkg",
        "version": "1.1.0",
        "architecture": "all",
        "source": {"type": "apt", "repository_url": "file:///srv/repo"},
    }
    target.update(target_overrides)
    return {"correlation_id": "123e4567-e89b-12d3-a456-426614174000",
            "device_id": "edge-sim-01", "target": target}


class TestRollbackToAbsentSkipsHealth(unittest.TestCase):
    def test_remove_rollback_does_not_run_health_check(self):
        runner = FakeRunner(dpkg_version=None, health_rc=1)
        ex = AptExecutor(health_command="grep -qx healthy /marker",
                         repo_key_path="/srv/repo/key.asc", use_sudo=False,
                         runner=runner)
        # Must not raise even though the (never invoked) health command would fail.
        ex.rollback(cmd(), "0.0.0")
        self.assertTrue(runner.called("apt-get remove"))
        self.assertFalse(runner.health_called())


class TestRollbackDowngradeHealth(unittest.TestCase):
    def test_downgrade_rollback_health_failure_is_rollback_failed(self):
        runner = FakeRunner(dpkg_version="1.0.0", health_rc=1)
        ex = AptExecutor(health_command="grep -qx healthy /marker",
                         repo_key_path="/srv/repo/key.asc", use_sudo=False,
                         runner=runner)
        with self.assertRaises(PhaseError) as ctx:
            ex.rollback(cmd(), "1.0.0")
        self.assertEqual(ctx.exception.error_code, "ROLLBACK_FAILED")
        self.assertTrue(runner.called("--allow-downgrades"))
        self.assertTrue(runner.health_called())


class TestDeb822InjectionRefused(unittest.TestCase):
    def _executor(self, **kw):
        runner = FakeRunner()
        ex = AptExecutor(repo_key_path="/srv/repo/key.asc", use_sudo=False,
                         runner=runner, **kw)
        return ex, runner

    def test_newline_in_repository_url_refused(self):
        ex, runner = self._executor()
        evil = cmd()
        evil["target"]["source"]["repository_url"] = "file:///srv/repo\nTrusted: yes"
        with self.assertRaises(PhaseError) as ctx:
            ex.download(evil)
        self.assertEqual(ctx.exception.error_code, "DOWNLOAD_FAILED")
        self.assertFalse(runner.called("tee"))

    def test_bad_scheme_refused(self):
        ex, runner = self._executor()
        evil = cmd()
        evil["target"]["source"]["repository_url"] = "gopher://example.internal/repo"
        with self.assertRaises(PhaseError) as ctx:
            ex.download(evil)
        self.assertEqual(ctx.exception.error_code, "DOWNLOAD_FAILED")
        self.assertFalse(runner.called("tee"))

    def test_newline_in_apt_suites_refused(self):
        ex, runner = self._executor(apt_suites="bookworm\nTrusted: yes")
        with self.assertRaises(PhaseError) as ctx:
            ex.download(cmd())
        self.assertEqual(ctx.exception.error_code, "DOWNLOAD_FAILED")
        self.assertFalse(runner.called("tee"))

    def test_clean_url_writes_source(self):
        ex, runner = self._executor()
        ex.download(cmd())
        self.assertTrue(runner.called("tee"))
        tee_input = [i for c, i in zip(runner.calls, runner.inputs) if "tee" in " ".join(c)][0]
        self.assertIn("Signed-By: /srv/repo/key.asc", tee_input)
        self.assertIn("Suites: bookworm", tee_input)


if __name__ == "__main__":
    unittest.main()
