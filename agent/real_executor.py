"""Real apt-based executor for the edge fleet device agent (stage 2.4).

Privilege model (honest):
- This executor performs REAL package operations (apt-get update/install/remove)
  and writes the apt deb822 source file. These actions require root-equivalent
  privileges.
- In production the agent runs as a systemd DynamicUser and must be granted a
  narrowly-scoped privilege mechanism for EXACTLY these mutating commands:
    - apt-get update
    - apt-get install -y --no-install-recommends [--allow-downgrades] <pkg>=<ver>
    - apt-get remove -y <pkg>
    - tee /etc/apt/sources.list.d/edge-fleet-updater.sources (stdin = source content)
  Recommended shape: a dedicated sudoers drop-in (sudo -n, no password) or a
  small privileged helper invoked by the agent. Do NOT grant blanket root.
- When the agent is already running as root (e.g. container/root test runs) the
  executor runs the commands directly with no sudo prefix.
- Read-only probes (dpkg-query, sha256sum) never use sudo.

Offline-bundle manifest signature verification:
- sha256sum -c MANIFEST.sha256 is always performed for offline_bundle sources.
- If both bundle-manifest-signing-key.asc and MANIFEST.sha256.asc exist in the
  bundle directory, the manifest signature is also verified with gpg using an
  isolated temporary GNUPGHOME (import key, verify, then kill gpg-agent and
  remove the temp dir). This is a convenience on-device check; bundle creation
  / signing remains the responsibility of the stage-2.2 bundle scripts.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from agent.core import PhaseError


Runner = Callable[[list[str], float | None, str | None, str | None], Any]

_ERROR_CODE_FOR_PHASE = {
    "download": "DOWNLOAD_FAILED",
    "install": "INSTALL_FAILED",
    "verify": "VERIFY_FAILED",
    "rollback": "ROLLBACK_FAILED",
}


def _default_runner(
    argv: list[str],
    timeout: float | None,
    input_text: str | None,
    cwd: str | None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        input=input_text,
        cwd=cwd,
    )


def _tail_output(proc: Any, limit: int = 500) -> str:
    parts: list[str] = []
    for name in ("stderr", "stdout"):
        value = getattr(proc, name, None)
        if value is None:
            continue
        if not isinstance(value, str):
            try:
                value = value.decode("utf-8", errors="replace")
            except Exception:
                value = str(value)
        value = value.strip()
        if value:
            parts.append(f"{name}={value[-limit:]}")
    return " | ".join(parts) if parts else "(no output)"


def _cmd_str(argv: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in argv)


class AptExecutor:
    """Executor that performs real apt-based package operations."""

    def __init__(
        self,
        *,
        health_command: str | None = None,
        health_timeout_s: float = 30.0,
        repo_key_path: str | Path | None = None,
        bundle_dir: str | Path | None = None,
        sources_file: str | Path = "/etc/apt/sources.list.d/edge-fleet-updater.sources",
        apt_suites: str = "bookworm",
        apt_timeout_s: float = 600.0,
        runner: Runner | None = None,
        use_sudo: bool | None = None,
    ) -> None:
        self.health_command = health_command
        self.health_timeout_s = float(health_timeout_s)
        self.repo_key_path = Path(repo_key_path) if repo_key_path else None
        self.bundle_dir = Path(bundle_dir) if bundle_dir else None
        self.sources_file = Path(sources_file)
        # Space-separated deb822 Suites list. Multiple suites are how a
        # reprepro demo repo keeps several package versions installable at
        # once (one distribution per version — reprepro keeps only the
        # newest version per distribution; verified empirically).
        self.apt_suites = apt_suites
        self.apt_timeout_s = float(apt_timeout_s)
        self._runner: Runner = runner or _default_runner
        if use_sudo is None:
            self._use_sudo = os.geteuid() != 0 and shutil.which("sudo") is not None
        else:
            self._use_sudo = bool(use_sudo)

    def _sudo_prefix(self) -> list[str]:
        return ["sudo", "-n"] if self._use_sudo else []

    def _run(
        self,
        argv: list[str],
        phase: str,
        timeout: float | None = None,
        input_text: str | None = None,
        cwd: str | None = None,
        sudo: bool = False,
    ) -> Any:
        full_argv = (self._sudo_prefix() + list(argv)) if sudo else list(argv)
        try:
            proc = self._runner(full_argv, timeout, input_text, cwd)
        except subprocess.TimeoutExpired as exc:
            detail = f"command timed out after {timeout}s: {_cmd_str(full_argv)}"
            # Include any partial output if present on the exception.
            out = getattr(exc, "stdout", None) or ""
            err = getattr(exc, "stderr", None) or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", errors="replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace")
            tail = (err.strip() or out.strip())
            if tail:
                detail += f" | {tail[-500:]}"
            raise PhaseError(phase, _ERROR_CODE_FOR_PHASE[phase], detail) from exc

        rc = getattr(proc, "returncode", None)
        if rc != 0:
            detail = f"command failed (rc={rc}): {_cmd_str(full_argv)} | {_tail_output(proc)}"
            raise PhaseError(phase, _ERROR_CODE_FOR_PHASE[phase], detail)
        return proc

    def _target(self, cmd: dict) -> dict:
        target = cmd.get("target")
        if not isinstance(target, dict):
            raise PhaseError("download", "DOWNLOAD_FAILED", "command missing target object")
        return target

    def _source(self, target: dict, phase: str) -> dict:
        source = target.get("source")
        if not isinstance(source, dict):
            raise PhaseError(phase, _ERROR_CODE_FOR_PHASE[phase], "target missing source object")
        return source

    def _ensure_apt_source(self, cmd: dict) -> None:
        target = self._target(cmd)
        source = self._source(target, "download")
        repo_url = (source.get("repository_url") or "").strip()
        if not repo_url:
            # Operator pre-provisioned the source; nothing to rewrite.
            return
        if self.repo_key_path is None:
            raise PhaseError(
                "download",
                "DOWNLOAD_FAILED",
                "repository_url given but no repo signing key configured (refusing unsigned repo)",
            )
        # The repository_url comes from the (untrusted) MQTT command and
        # apt_suites from the environment; both are line-interpolated into
        # a deb822 file written as root via tee. Reject CR/LF/NUL (and any
        # whitespace in the URL) outright so a crafted value cannot inject
        # extra deb822 fields/stanzas (e.g. "Trusted: yes") that would
        # silently defeat the Signed-By guard above.
        if any(c in repo_url for c in ("\r", "\n", "\x00", " ", "\t")):
            raise PhaseError(
                "download", "DOWNLOAD_FAILED",
                "repository_url contains forbidden characters (refusing to write apt source)",
            )
        if not repo_url.startswith(("http://", "https://", "file:")):
            raise PhaseError(
                "download", "DOWNLOAD_FAILED",
                f"unsupported repository_url scheme (refusing): {repo_url.split(':')[0]!r}",
            )
        suites = str(self.apt_suites).strip()
        if not suites or any(c in suites for c in ("\r", "\n", "\x00", ":")) \
                or not all(tok.replace("-", "").replace("_", "").replace(".", "").isalnum()
                           for tok in suites.split()):
            raise PhaseError(
                "download", "DOWNLOAD_FAILED",
                f"invalid apt suites configured (refusing to write apt source): {self.apt_suites!r}",
            )
        if any(c in str(self.repo_key_path) for c in ("\r", "\n", "\x00")):
            raise PhaseError(
                "download", "DOWNLOAD_FAILED",
                "repo_key_path contains forbidden characters",
            )
        content = (
            "Types: deb\n"
            f"URIs: {repo_url}\n"
            f"Suites: {self.apt_suites}\n"
            "Components: main\n"
            f"Signed-By: {self.repo_key_path}\n"
        )
        # Idempotent rewrite via tee (mutating, sudo when needed).
        self._run(
            ["tee", str(self.sources_file)],
            phase="download",
            input_text=content,
            sudo=True,
            timeout=30.0,
        )

    def _verify_bundle_manifest_signature(self, bundle_dir: Path) -> None:
        key_path = bundle_dir / "bundle-manifest-signing-key.asc"
        sig_path = bundle_dir / "MANIFEST.sha256.asc"
        manifest_path = bundle_dir / "MANIFEST.sha256"
        if not (key_path.exists() and sig_path.exists()):
            return
        if not manifest_path.exists():
            raise PhaseError(
                "download",
                "DOWNLOAD_FAILED",
                "MANIFEST.sha256.asc present but MANIFEST.sha256 is missing",
            )
        gnupghome = tempfile.mkdtemp(prefix="efu-gpg-")
        try:
            self._run(
                ["gpg", "--homedir", gnupghome, "--batch", "--import", str(key_path)],
                phase="download",
                timeout=30.0,
                sudo=False,
            )
            self._run(
                [
                    "gpg",
                    "--homedir",
                    gnupghome,
                    "--batch",
                    "--verify",
                    str(sig_path),
                    str(manifest_path),
                ],
                phase="download",
                timeout=30.0,
                sudo=False,
            )
        finally:
            # Best-effort gpg-agent cleanup; never mask the original error.
            try:
                subprocess.run(
                    ["gpgconf", "--homedir", gnupghome, "--kill", "gpg-agent"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                pass
            shutil.rmtree(gnupghome, ignore_errors=True)

    def _dpkg_version(self, package: str, phase: str) -> str:
        proc = self._run(
            ["dpkg-query", "-W", "-f=${Version}", package],
            phase=phase,
            timeout=30.0,
            sudo=False,
        )
        out = getattr(proc, "stdout", "")
        if not isinstance(out, str):
            out = str(out)
        return out.strip()

    def _run_health_check(self, phase: str) -> None:
        if not self.health_command:
            return
        proc = None
        argv = ["/bin/bash", "-lc", self.health_command]
        try:
            proc = self._runner(argv, self.health_timeout_s, None, None)
        except subprocess.TimeoutExpired as exc:
            out = getattr(exc, "stdout", None) or ""
            err = getattr(exc, "stderr", None) or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", errors="replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace")
            tail = (err.strip() or out.strip() or "(no output)")[-500:]
            code = _ERROR_CODE_FOR_PHASE[phase]
            if phase == "rollback":
                raise PhaseError(
                    "rollback",
                    "ROLLBACK_FAILED",
                    f"rollback health check timed out after {self.health_timeout_s}s | {tail}",
                ) from exc
            raise PhaseError(phase, code, f"health check timed out after {self.health_timeout_s}s | {tail}") from exc

        rc = getattr(proc, "returncode", None)
        if rc != 0:
            tail = _tail_output(proc)
            code = _ERROR_CODE_FOR_PHASE[phase]
            if phase == "rollback":
                raise PhaseError(
                    "rollback",
                    "ROLLBACK_FAILED",
                    f"rollback installed but health check still failing (rc={rc}) | {tail}",
                )
            raise PhaseError(phase, code, f"health check failed (rc={rc}) | {tail}")

    def download(self, cmd: dict) -> None:
        target = self._target(cmd)
        source = self._source(target, "download")
        source_type = (source.get("type") or "").strip()

        if source_type == "offline_bundle":
            if self.bundle_dir is None:
                raise PhaseError("download", "DOWNLOAD_FAILED", "no bundle_dir configured")
            # Verify manifest checksums (no sudo).
            self._run(
                ["sha256sum", "-c", "MANIFEST.sha256"],
                phase="download",
                cwd=str(self.bundle_dir),
                timeout=self.apt_timeout_s,
                sudo=False,
            )
            # Optional manifest signature verification (no sudo).
            self._verify_bundle_manifest_signature(self.bundle_dir)
            return

        # apt source type (default path)
        self._ensure_apt_source(cmd)
        self._run(
            ["apt-get", "update"],
            phase="download",
            sudo=True,
            timeout=self.apt_timeout_s,
        )

    def install(self, cmd: dict) -> None:
        target = self._target(cmd)
        package = target.get("package")
        version = target.get("version")
        if not package or not version:
            raise PhaseError("install", "INSTALL_FAILED", "target missing package or version")
        self._run(
            [
                "apt-get",
                "install",
                "-y",
                "--no-install-recommends",
                f"{package}={version}",
            ],
            phase="install",
            sudo=True,
            timeout=self.apt_timeout_s,
        )

    def verify(self, cmd: dict) -> None:
        target = self._target(cmd)
        package = target.get("package")
        version = target.get("version")
        if not package or not version:
            raise PhaseError("verify", "VERIFY_FAILED", "target missing package or version")
        installed = self._dpkg_version(str(package), phase="verify")
        if installed != str(version):
            raise PhaseError(
                "verify",
                "VERIFY_FAILED",
                f"installed version mismatch: expected {version!r}, got {installed!r}",
            )
        self._run_health_check("verify")

    def rollback(self, cmd: dict, from_version: str | None) -> None:
        target = self._target(cmd)
        package = target.get("package")
        if not package:
            raise PhaseError("rollback", "ROLLBACK_FAILED", "target missing package")

        pkg = str(package)
        if from_version in (None, "", "0.0.0"):
            self._run(
                ["apt-get", "remove", "-y", pkg],
                phase="rollback",
                sudo=True,
                timeout=self.apt_timeout_s,
            )
            # Confirm absence: dpkg-query should fail or report empty.
            # Use runner directly so a non-zero exit is interpreted as "absent",
            # not as a rollback command failure.
            try:
                proc = self._runner(
                    ["dpkg-query", "-W", "-f=${Version}", pkg],
                    30.0,
                    None,
                    None,
                )
            except subprocess.TimeoutExpired as exc:
                raise PhaseError(
                    "rollback",
                    "ROLLBACK_FAILED",
                    f"dpkg-query timed out while confirming removal of {pkg}",
                ) from exc
            rc = getattr(proc, "returncode", 1)
            out = getattr(proc, "stdout", "")
            if not isinstance(out, str):
                out = str(out)
            if rc == 0 and out.strip():
                raise PhaseError(
                    "rollback",
                    "ROLLBACK_FAILED",
                    f"package {pkg} still installed after remove (version {out.strip()!r})",
                )
            # Rollback-to-absent succeeded: do NOT run the post-rollback
            # health check. The health command asserts the *target* service
            # is healthy; after a remove there is deliberately no such
            # service, so it would always fail and misreport a successful
            # rollback-to-absent as ROLLBACK_FAILED (found in review; the
            # health check only makes sense when a previous version was
            # restored, in the else branch below).
            return
        else:
            fv = str(from_version)
            self._run(
                [
                    "apt-get",
                    "install",
                    "-y",
                    "--no-install-recommends",
                    "--allow-downgrades",
                    f"{pkg}={fv}",
                ],
                phase="rollback",
                sudo=True,
                timeout=self.apt_timeout_s,
            )
            installed = self._dpkg_version(pkg, phase="rollback")
            if installed != fv:
                raise PhaseError(
                    "rollback",
                    "ROLLBACK_FAILED",
                    f"rollback version mismatch: expected {fv!r}, got {installed!r}",
                )

        # Health check after rollback too (failure => ROLLBACK_FAILED).
        self._run_health_check("rollback")
