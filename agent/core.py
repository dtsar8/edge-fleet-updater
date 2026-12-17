from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Callable, Any
import json
import logging
import os
import time
import shutil
import subprocess
from datetime import datetime, timezone
import jsonschema

logger = logging.getLogger(__name__)


def _default_schemas_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "docs" / "contracts" / "schemas"


@dataclass
class AgentConfig:
    device_id: str
    state_path: Path
    schemas_dir: Path = field(default_factory=_default_schemas_dir)
    supported_major: int = 1
    min_free_bytes: int = 50 * 1024 * 1024
    production_flag_path: Path | None = None

    def __post_init__(self) -> None:
        # Defensive coercion: an explicit schemas_dir=None (as agent/main.py
        # used to pass) must mean "use the default", not crash later with
        # TypeError on the first schema load. Likewise accept str paths.
        if self.schemas_dir is None:
            self.schemas_dir = _default_schemas_dir()
        elif isinstance(self.schemas_dir, str):
            self.schemas_dir = Path(self.schemas_dir)
        if isinstance(self.state_path, str):
            self.state_path = Path(self.state_path)


class PhaseError(Exception):
    """Raised by executor to signal phase failure."""
    def __init__(self, phase: str, error_code: str, detail: str):
        self.phase = phase
        self.error_code = error_code
        self.detail = detail
        super().__init__(f"Phase {phase}: {error_code} - {detail}")


class CrashSimulation(Exception):
    """Raised by executor for test/crash injection; must propagate uncaught."""
    pass


class StateStore:
    """Atomic key-value store persisted as JSON on disk."""
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict | None:
        """Load state dict; None if missing/unreadable/corrupt JSON (never raise)."""
        try:
            with open(self.path, 'r') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            return data
        except (FileNotFoundError, json.JSONDecodeError, OSError, PermissionError):
            return None

    def save(self, state: dict) -> None:
        """Atomically write state: tmp file in same dir, flush+fsync, os.replace, best-effort fsync dir."""
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix('.tmp')
        try:
            with open(tmp_path, 'w') as f:
                json.dump(state, f)
            try:
                fd = os.open(tmp_path, os.O_RDONLY)
                os.fsync(fd)
                os.close(fd)
            except OSError:
                pass
            try:
                dir_fd = os.open(self.path.parent, os.O_RDONLY)
                os.fsync(dir_fd)
                os.close(dir_fd)
            except OSError:
                pass
            os.replace(tmp_path, self.path)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


class SimulatedExecutor:
    """Executor with optional delay, controlled failure, and crash injection for testing."""
    def __init__(self, delay_s: float = 0.0, fail_at: str | None = None, crash_at: str | None = None):
        self.delay_s = delay_s
        self.fail_at = fail_at
        self.crash_at = crash_at
        self.calls = {"download": 0, "install": 0, "verify": 0}
        self.rollback_calls = 0

    def download(self, cmd: dict) -> None:
        self.calls["download"] += 1
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if self.crash_at == "download":
            raise CrashSimulation()
        if self.fail_at == "download":
            raise PhaseError("download", "DOWNLOAD_FAILED", "download failed")

    def install(self, cmd: dict) -> None:
        self.calls["install"] += 1
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if self.crash_at == "install":
            raise CrashSimulation()
        if self.fail_at == "install":
            raise PhaseError("install", "INSTALL_FAILED", "install failed")

    def verify(self, cmd: dict) -> None:
        self.calls["verify"] += 1
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if self.crash_at == "verify":
            raise CrashSimulation()
        if self.fail_at == "verify":
            raise PhaseError("verify", "VERIFY_FAILED", "verify failed")

    def rollback(self, cmd, from_version):
        self.rollback_calls += 1
        if self.crash_at == "rollback":
            raise CrashSimulation()
        if self.fail_at == "rollback":
            raise PhaseError("rollback", "ROLLBACK_FAILED", "simulated rollback failure")


def _format_utc(dt: datetime) -> str:
    """Format a tz-aware UTC datetime as ISO string with Z suffix."""
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_utc(date_str: str) -> datetime:
    """Parse an ISO date-time string, accepting Z or +00:00 suffix."""
    s = date_str.replace('Z', '+00:00')
    return datetime.fromisoformat(s)


# Phase name mapping for status schema compliance (lowercase executor names -> capitalized status names)
_PHASE_STATES = {"download": "Downloading", "install": "Installing", "verify": "Verifying"}


class AgentCore:
    """Core device-agent logic for the MQTT fleet updater."""
    def __init__(self, config: AgentConfig, publisher, executor=None,
                 installed_version_provider: Callable[[str], str | None] = None,
                 disk_free_bytes_provider: Callable[[Path], int] = None,
                 clock: Callable[[], datetime] = None):
        self.config = config
        self.publisher = publisher
        self.state_store = StateStore(config.state_path)

        if executor is not None:
            self.executor = executor
        else:
            self.executor = SimulatedExecutor()

        if installed_version_provider is not None:
            self.installed_version_provider = installed_version_provider
        else:
            self.installed_version_provider = self._default_installed_version

        if disk_free_bytes_provider is not None:
            self.disk_free_bytes_provider = disk_free_bytes_provider
        else:
            self.disk_free_bytes_provider = self._default_disk_free_bytes

        if clock is not None:
            self.clock = clock
        else:
            self.clock = lambda: datetime.now(timezone.utc)

        self._update_cmd_validator = None
        self._status_validator = None
        self._result_validator = None

    def _default_installed_version(self, pkg: str) -> str | None:
        try:
            result = subprocess.run(
                ["dpkg-query", "-W", "-f=${Version}", pkg],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception:
            pass
        return None

    def _default_disk_free_bytes(self, path: Path) -> int:
        try:
            usage = shutil.disk_usage(path.parent)
            return usage.free
        except Exception:
            return 0

    # ------------------------------------------------------------------
    # Schema validator caching
    # ------------------------------------------------------------------
    def _get_update_cmd_validator(self):
        if self._update_cmd_validator is None:
            schema_path = self.config.schemas_dir / "update-command.schema.json"
            with open(schema_path, 'r') as f:
                schema = json.load(f)
            self._update_cmd_validator = jsonschema.Draft202012Validator(schema)
        return self._update_cmd_validator

    def _get_status_validator(self):
        if self._status_validator is None:
            schema_path = self.config.schemas_dir / "status.schema.json"
            with open(schema_path, 'r') as f:
                schema = json.load(f)
            self._status_validator = jsonschema.Draft202012Validator(schema)
        return self._status_validator

    def _get_result_validator(self):
        if self._result_validator is None:
            schema_path = self.config.schemas_dir / "result.schema.json"
            with open(schema_path, 'r') as f:
                schema = json.load(f)
            self._result_validator = jsonschema.Draft202012Validator(schema)
        return self._result_validator

    # ------------------------------------------------------------------
    # Status payload construction (internal, validated against status schema)
    # ------------------------------------------------------------------
    def _build_status_payload(self, correlation_id: str | None, state: str,
                              reported_at: str, current_version: str | None = None,
                              target_version: str | None = None,
                              detail: str | None = None,
                              progress_percent: int | None = None) -> dict:
        payload = {
            "schema_version": "1.0",
            "correlation_id": correlation_id,
            "device_id": self.config.device_id,
            "state": state,
            "reported_at": reported_at,
        }
        if current_version is not None:
            payload["current_version"] = current_version
        if target_version is not None:
            payload["target_version"] = target_version
        if detail is not None and detail != "":
            payload["detail"] = detail
        if progress_percent is not None:
            payload["progress_percent"] = progress_percent
        return payload

    def _build_result_payload(self, correlation_id: str, outcome: str,
                              from_version: str, to_version: str,
                              started_at: str, finished_at: str,
                              error_code: str | None = None,
                              error_detail: str | None = None) -> dict:
        sa = datetime.fromisoformat(started_at.replace('Z', '+00:00')).replace(tzinfo=timezone.utc)
        fa = datetime.fromisoformat(finished_at.replace('Z', '+00:00')).replace(tzinfo=timezone.utc)
        duration_s = max(0.0, (fa - sa).total_seconds())
        payload = {
            "schema_version": "1.0",
            "correlation_id": correlation_id,
            "device_id": self.config.device_id,
            "outcome": outcome,
            "from_version": from_version,
            "to_version": to_version,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_s": duration_s,
        }
        if error_code is not None:
            payload["error_code"] = error_code
        if error_detail is not None:
            payload["error_detail"] = error_detail
        return payload

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------
    def _validate_against_status(self, payload: dict) -> None:
        self._get_status_validator().validate(payload)

    def _validate_against_result(self, payload: dict) -> None:
        self._get_result_validator().validate(payload)

    # ------------------------------------------------------------------
    # Persist + publish status (persist state first, then publish)
    # ------------------------------------------------------------------
    def _persist_and_publish_status(self, state_dict: dict) -> None:
        """Persist state dict, then publish status payload derived from it."""
        self.state_store.save(state_dict)
        correlation_id = state_dict.get("correlation_id")
        state = state_dict.get("state")
        # Capitalize phase names for schema compliance (e.g. "download" -> "Downloading")
        if state in _PHASE_STATES:
            state = _PHASE_STATES[state]
        target = state_dict.get("target", {})

        payload = self._build_status_payload(
            correlation_id=correlation_id,
            state=state,
            reported_at=_format_utc(self.clock()),
            current_version=state_dict.get("from_version"),
            target_version=target.get("version"),
        )
        self._validate_against_status(payload)
        self.publisher.publish_status(payload)

    # ------------------------------------------------------------------
    # Terminal result publication from a stored result dict
    # ------------------------------------------------------------------
    def _publish_result_from_stored(self, correlation_id: str) -> None:
        """Publish the cached result from a terminal stored state."""
        stored = self.state_store.load()
        if stored is None or stored.get("result") is None:
            return
        result = stored["result"]
        started_at = result.get("started_at", "")
        finished_at = result.get("finished_at")
        if finished_at is None:
            finished_at = _format_utc(self.clock())
        payload = self._build_result_payload(
            correlation_id=correlation_id,
            outcome=result.get("outcome", "failed"),
            from_version=result.get("from_version", "0.0.0"),
            to_version=result.get("to_version", "0.0.0"),
            started_at=started_at,
            finished_at=finished_at,
            error_code=result.get("error_code"),
            error_detail=result.get("error_detail"),
        )
        self._validate_against_result(payload)
        self.publisher.publish_result(payload)

    # ------------------------------------------------------------------
    # handle_raw: decode utf-8, parse JSON, delegate to handle_command
    # ------------------------------------------------------------------
    def handle_raw(self, data: bytes) -> None:
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError as e:
            logger.warning(f"handle_raw: utf-8 decode error: {e}")
            return
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as e:
            logger.warning(f"handle_raw: json decode error: {e}")
            return
        self.handle_command(payload)

    # ------------------------------------------------------------------
    # Main command handler
    # ------------------------------------------------------------------
    def handle_command(self, payload) -> None:
        # 1. payload must be a dict
        if not isinstance(payload, dict):
            logger.warning("handle_command: payload is not a dict")
            return

        # 2. Schema validation (update-command schema, Draft202012)
        validator = self._get_update_cmd_validator()
        correlation_id = payload.get("correlation_id")
        device_id = payload.get("device_id")

        try:
            validator.validate(payload)
        except jsonschema.ValidationError as e:
            # Schema validation failed
            # If device_id present and != config.device_id -> log+return (not ours)
            if device_id is not None and device_id != self.config.device_id:
                logger.warning("handle_command: device_id mismatch, not our device")
                return
            if correlation_id is not None:
                # Publish Rejected status + rejected result (persisted first,
                # so a redelivery of this correlation republishes the cached
                # rejection instead of being re-evaluated)
                status_payload = self._build_status_payload(
                    correlation_id=correlation_id, state="Rejected",
                    reported_at=_format_utc(self.clock()),
                    detail=f"schema validation failed: {e.message}")
                result_payload = self._build_result_payload(
                    correlation_id=correlation_id, outcome="rejected",
                    from_version="0.0.0", to_version="0.0.0",
                    started_at=_format_utc(self.clock()),
                    finished_at=_format_utc(self.clock()),
                    error_code="PRECHECK_FAILED",
                    error_detail=f"schema validation failed: {e.message}")
                self._validate_against_status(status_payload)
                self._validate_against_result(result_payload)
                self._persist_rejected(correlation_id, result_payload)
                self.publisher.publish_status(status_payload)
                self.publisher.publish_result(result_payload)
                return
            else:
                logger.warning(f"handle_command: schema validation failed: {e.message}")
                return

        # 3. schema_version major check
        try:
            smv = int(payload["schema_version"].split(".")[0])
        except (KeyError, ValueError, IndexError):
            logger.warning("handle_command: missing/invalid schema_version")
            return
        if smv != self.config.supported_major:
            if correlation_id is not None:
                self._publish_rejected_for_major(correlation_id)
            return

        # 4. device_id mismatch -> log+return silently
        if device_id != self.config.device_id:
            logger.warning("handle_command: device_id mismatch, silently returning")
            return

        # 5. Dedup / single-flight checks (BEFORE prechecks)
        stored = self.state_store.load()
        payload_cid = payload.get("correlation_id")

        # Case A: stored correlation_id matches payload correlation_id
        if stored is not None and stored.get("correlation_id") == payload_cid:
            stored_state = stored.get("state")
            terminal_states = {"Done", "Failed", "RolledBack", "Rejected"}
            if stored_state in terminal_states and stored.get("result") is not None:
                # Terminal with cached result: republish status + cached result; return WITHOUT executing
                self._persist_and_publish_status(stored)
                self._publish_result_from_stored(payload_cid)
                return
            else:
                # Active: republish current status only; return
                self._persist_and_publish_status(stored)
                return

        # Case B: stored is active with a different correlation_id (single-flight conflict)
        # Only reject if stored has a non-None correlation_id different from payload's
        if (stored is not None and stored.get("correlation_id") is not None
                and stored.get("state") in ("Accepted", "Downloading", "Installing", "Verifying")
                and stored.get("correlation_id") != payload_cid):
            if payload_cid is not None:
                self._publish_rejected_for_single_flight(payload_cid)
            return
        # If there's no stored state, or stored is terminal with a different correlation,
        # or stored correlation_id is None, we fall through to prechecks below.

        # 6. Prechecks (in the specified order), each -> Rejected status+result on failure
        target = payload.get("target", {})

        # 6.1 deadline_at
        deadline_at = target.get("deadline_at")
        if deadline_at is not None:
            try:
                deadline_dt = _parse_utc(deadline_at)
                if self.clock() > deadline_dt:
                    if payload_cid is not None:
                        self._handle_rejected(payload_cid, "DEADLINE_EXCEEDED", "deadline passed before accept")
                    else:
                        logger.warning("handle_command: deadline passed before accept")
                    return
            except (ValueError, TypeError):
                pass  # malformed deadline_at, continue with other prechecks

        # 6.2 production_flag_path
        if self.config.production_flag_path is not None and self.config.production_flag_path.exists():
            if payload_cid is not None:
                self._handle_rejected(payload_cid, "PRECHECK_FAILED",
                                      "machine in production (maintenance flag present)")
            return

        # 6.3 disk_free_bytes
        min_free = self.config.min_free_bytes
        free = self.disk_free_bytes_provider(self.config.state_path)
        if free < min_free:
            if payload_cid is not None:
                self._handle_rejected(payload_cid, "PRECHECK_FAILED", "insufficient disk space")
            return

        # 6.4 already at target version
        pkg = target.get("package", "")
        tgt_ver = target.get("version", "")
        installed_ver = self.installed_version_provider(pkg)
        if installed_ver == tgt_ver:
            if payload_cid is not None:
                self._handle_rejected(payload_cid, "PRECHECK_FAILED", "already at target version")
            return

        # 7. All prechecks passed — start happy-path execution
        self._execute(payload, from_version=installed_ver if installed_ver else "0.0.0", started_at=self.clock())

    # ------------------------------------------------------------------
    # Persist a terminal Rejected state so a redelivered duplicate of the
    # same correlation_id republishes the cached result instead of being
    # re-evaluated (ADR-0001 idempotency: same correlation => do not re-run;
    # a re-evaluated rejection could flip to acceptance if the failing
    # condition (disk, maintenance flag, deadline edge) has since changed).
    # Never clobbers an in-flight operation owned by a different correlation
    # (single-flight rejection path) — that rejection is simply not cached.
    # ------------------------------------------------------------------
    def _persist_rejected(self, correlation_id: str, result_payload: dict) -> None:
        stored = self.state_store.load()
        active_states = ("Accepted", "Downloading", "Installing", "Verifying")
        if (stored is not None and stored.get("state") in active_states
                and stored.get("correlation_id") != correlation_id):
            return
        self.state_store.save({
            "correlation_id": correlation_id,
            "state": "Rejected",
            "target": {},
            "from_version": result_payload.get("from_version", "0.0.0"),
            "started_at": result_payload.get("started_at"),
            "result": result_payload,
            "updated_at": _format_utc(self.clock()),
        })

    # ------------------------------------------------------------------
    # Helper: publish rejected for schema major mismatch
    # ------------------------------------------------------------------
    def _publish_rejected_for_major(self, correlation_id: str) -> None:
        status_payload = self._build_status_payload(
            correlation_id=correlation_id, state="Rejected",
            reported_at=_format_utc(self.clock()), detail="unsupported schema major")
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="rejected",
            from_version="0.0.0", to_version="0.0.0",
            started_at=_format_utc(self.clock()),
            finished_at=_format_utc(self.clock()),
            error_code="PRECHECK_FAILED", error_detail="unsupported schema major")
        self._validate_against_status(status_payload)
        self._validate_against_result(result_payload)
        self._persist_rejected(correlation_id, result_payload)
        self.publisher.publish_status(status_payload)
        self.publisher.publish_result(result_payload)

    # ------------------------------------------------------------------
    # Helper: publish rejected for single-flight conflict
    # ------------------------------------------------------------------
    def _publish_rejected_for_single_flight(self, correlation_id: str) -> None:
        status_payload = self._build_status_payload(
            correlation_id=correlation_id, state="Rejected",
            reported_at=_format_utc(self.clock()), detail="update already in progress")
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="rejected",
            from_version="0.0.0", to_version="0.0.0",
            started_at=_format_utc(self.clock()),
            finished_at=_format_utc(self.clock()),
            error_code="PRECHECK_FAILED", error_detail="update already in progress")
        self._validate_against_status(status_payload)
        self._validate_against_result(result_payload)
        # NOTE: _persist_rejected deliberately no-ops here (a different
        # correlation owns the active operation) — see its docstring.
        self._persist_rejected(correlation_id, result_payload)
        self.publisher.publish_status(status_payload)
        self.publisher.publish_result(result_payload)

    # ------------------------------------------------------------------
    # Helper: publish rejected for precheck failures (shared implementation)
    # ------------------------------------------------------------------
    def _handle_rejected(self, correlation_id: str, error_code: str, detail: str) -> None:
        status_payload = self._build_status_payload(
            correlation_id=correlation_id, state="Rejected",
            reported_at=_format_utc(self.clock()), detail=detail)
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="rejected",
            from_version="0.0.0", to_version="0.0.0",
            started_at=_format_utc(self.clock()),
            finished_at=_format_utc(self.clock()),
            error_code=error_code, error_detail=detail)
        self._validate_against_status(status_payload)
        self._validate_against_result(result_payload)
        self._persist_rejected(correlation_id, result_payload)
        self.publisher.publish_status(status_payload)
        self.publisher.publish_result(result_payload)

    # ------------------------------------------------------------------
    # Happy-path execution _execute(cmd, from_version, started_at)
    # ------------------------------------------------------------------
    def _execute(self, cmd: dict, from_version: str, started_at: datetime,
                 announce_accepted: bool = True) -> None:
        """Execute the update workflow: download → install → verify.

        announce_accepted=False is used by startup_reconcile when resuming
        an already-announced operation (avoids a backward Accepted status
        after the persisted Downloading status was republished).
        """
        correlation_id = cmd.get("correlation_id")
        if correlation_id is None:
            logger.error("_execute: missing correlation_id in cmd")
            return

        target = cmd.get("target", {})

        # --- Persist+publish Accepted ---
        accepted_state = {
            "correlation_id": correlation_id,
            "state": "Accepted",
            "target": target,
            "from_version": from_version,
            "started_at": started_at.isoformat() if hasattr(started_at, 'isoformat') else str(started_at),
            "result": None,
            "updated_at": _format_utc(self.clock()),
        }
        if announce_accepted:
            self._persist_and_publish_status(accepted_state)
        else:
            self.state_store.save(accepted_state)

        # --- Phases: download, install, verify ---
        phases = ["download", "install", "verify"]

        for phase in phases:
            # Deadline re-check before install: deadline_at is an absolute
            # end-to-end bound (state machine: Downloading -> Rejected when
            # it passes before install begins). A slow download must not
            # install past the deadline just because receipt-time was fine.
            if phase == "install":
                deadline_at = target.get("deadline_at")
                if deadline_at:
                    try:
                        deadline_dt = _parse_utc(deadline_at)
                    except (ValueError, TypeError):
                        deadline_dt = None
                    if deadline_dt is not None and self.clock() > deadline_dt:
                        result_dict = {
                            "outcome": "rejected",
                            "from_version": from_version,
                            "to_version": target.get("version", from_version),
                            "started_at": accepted_state["started_at"],
                            "finished_at": _format_utc(self.clock()),
                            "duration_s": 0.0,
                            "error_code": "DEADLINE_EXCEEDED",
                            "error_detail": "deadline passed before install",
                        }
                        self.state_store.save({
                            "correlation_id": correlation_id,
                            "state": "Rejected",
                            "target": target,
                            "from_version": from_version,
                            "started_at": accepted_state["started_at"],
                            "result": result_dict,
                            "updated_at": _format_utc(self.clock()),
                        })
                        self._persist_and_publish_status(self.state_store.load())
                        result_payload = self._build_result_payload(
                            correlation_id=correlation_id, outcome="rejected",
                            from_version=from_version,
                            to_version=target.get("version", from_version),
                            started_at=accepted_state["started_at"],
                            finished_at=result_dict["finished_at"],
                            error_code="DEADLINE_EXCEEDED",
                            error_detail="deadline passed before install",
                        )
                        self._validate_against_result(result_payload)
                        self.publisher.publish_result(result_payload)
                        return

            # Persist+publish that phase state BEFORE calling executor
            phase_state = {
                "correlation_id": correlation_id,
                "state": _PHASE_STATES[phase],
                "target": target,
                "from_version": from_version,
                "started_at": accepted_state["started_at"],
                "result": None,
                "updated_at": _format_utc(self.clock()),
            }
            self._persist_and_publish_status(phase_state)

            # Call executor phase
            try:
                executor_method = getattr(self.executor, phase)
                executor_method(cmd)
                # Phase succeeded; continue to next phase
            except CrashSimulation:
                # Propagate uncrashed; no terminal publish.
                # The phase state is already persisted on disk for reconciliation.
                raise
            except PhaseError as e:
                # Terminal handling per phase
                if phase == "download":
                    # Download failure: nothing changed, no rollback attempted
                    terminal_state = "Failed"
                    outcome = "failed"
                    error_code = e.error_code
                    error_detail = e.detail
                elif phase in ("install", "verify"):
                    # Fresh install failed (nothing to restore) vs upgrade failure (rollback needed)
                    if (from_version is None or from_version == "" or from_version == "0.0.0") and phase == "install":
                        # Fresh install failed: nothing to restore, directly terminal Failed
                        terminal_state = "Failed"
                        outcome = "failed"
                        error_code = e.error_code
                        error_detail = e.detail
                    else:
                        # Attempt rollback: if executor has no callable rollback attr -> Failed + ROLLBACK_FAILED
                        rollback_attr = getattr(self.executor, "rollback", None)
                        if not callable(rollback_attr):
                            terminal_state = "Failed"
                            outcome = "failed"
                            error_code = "ROLLBACK_FAILED"
                            error_detail = "executor does not support rollback"
                        else:
                            # Call executor.rollback; CrashSimulation propagates uncaught
                            try:
                                rollback_attr(cmd, from_version)
                                # Rollback succeeded -> RolledBack with original error code
                                terminal_state = "RolledBack"
                                outcome = "rolled_back"
                                error_code = e.error_code
                                error_detail = e.detail
                            except PhaseError as rollback_e:
                                # Rollback failed -> Failed + ROLLBACK_FAILED, detail combines both messages
                                terminal_state = "Failed"
                                outcome = "failed"
                                error_code = "ROLLBACK_FAILED"
                                error_detail = f"{e.detail}; {rollback_e.detail}"
                            except CrashSimulation:
                                # Propagate uncaught everywhere including from rollback
                                raise
                else:
                    terminal_state = "Failed"
                    outcome = "failed"
                    error_code = "UNKNOWN"
                    error_detail = e.detail

                # Cache result into terminal state dict, persist, then publish
                result_dict = {
                    "outcome": outcome,
                    "from_version": from_version,
                    "to_version": target.get("version", from_version),
                    "started_at": accepted_state["started_at"],
                    "finished_at": _format_utc(self.clock()),
                    "duration_s": 0.0,
                    "error_code": error_code,
                    "error_detail": error_detail,
                }
                terminal_state_dict = {
                    "correlation_id": correlation_id,
                    "state": terminal_state,
                    "target": target,
                    "from_version": from_version,
                    "started_at": accepted_state["started_at"],
                    "result": result_dict,
                    "updated_at": _format_utc(self.clock()),
                }
                self.state_store.save(terminal_state_dict)
                self._persist_and_publish_status(terminal_state_dict)

                result_payload = self._build_result_payload(
                    correlation_id=correlation_id,
                    outcome=outcome,
                    from_version=from_version,
                    to_version=target.get("version", from_version),
                    started_at=accepted_state["started_at"],
                    finished_at=result_dict["finished_at"],
                    error_code=error_code,
                    error_detail=error_detail,
                )
                self._validate_against_result(result_payload)
                self.publisher.publish_result(result_payload)
                return  # stop executing further phases

        # --- All phases succeeded: persist Done, publish status + result ---
        done_state = {
            "correlation_id": correlation_id,
            "state": "Done",
            "target": target,
            "from_version": from_version,
            "started_at": accepted_state["started_at"],
            "result": {
                "outcome": "succeeded",
                "from_version": from_version,
                "to_version": target.get("version", from_version),
                "started_at": accepted_state["started_at"],
                "finished_at": _format_utc(self.clock()),
                "duration_s": 0.0,
                "error_code": None,
                "error_detail": None,
            },
            "updated_at": _format_utc(self.clock()),
        }
        # persist terminal state incl. result first
        self.state_store.save(done_state)
        # then publish status Done
        self._persist_and_publish_status(done_state)
        # then publish result succeeded
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="succeeded",
            from_version=from_version,
            to_version=target.get("version", from_version),
            started_at=done_state["started_at"],
            finished_at=done_state["result"]["finished_at"],
        )
        self._validate_against_result(result_payload)
        self.publisher.publish_result(result_payload)

    # ------------------------------------------------------------------
    # startup_reconcile
    # ------------------------------------------------------------------
    def startup_reconcile(self) -> None:
        """Reconcile on boot: replay persisted state, republish as needed."""
        stored = self.state_store.load()

        if stored is None:
            # No stored state -> publish birth status
            payload = self._build_status_payload(
                correlation_id=None, state="Idle",
                reported_at=_format_utc(self.clock()),
                current_version=None, target_version=None,
                detail="online, no operation")
            self._validate_against_status(payload)
            self.publisher.publish_status(payload)
            return

        state = stored.get("state")
        correlation_id = stored.get("correlation_id")
        terminal_states = {"Done", "Failed", "RolledBack", "Rejected"}

        # --- Stored terminal ---
        if state in terminal_states:
            # Republish status (terminal state)
            self._persist_and_publish_status(stored)
            # Republish cached result if present
            self._publish_result_from_stored(correlation_id)
            return

        # --- Stored active: republish persisted status first ---
        # The stored state is active (Accepted..Verifying)
        self._persist_and_publish_status(stored)

        # Reconstruct cmd dict from stored state (identity fields included so
        # a future real executor receives the same shape as a live command)
        target = stored.get("target", {})
        cmd = {
            "schema_version": "1.0",
            "correlation_id": correlation_id,
            "device_id": self.config.device_id,
            "command": "update",
            "issued_at": stored.get("started_at"),
            "target": {
                "package": target.get("package", ""),
                "version": target.get("version", ""),
                "architecture": target.get("architecture", "all"),
                "source": target.get("source", {}),
            },
        }

        # Determine continue behaviour per phase
        # Normalize state name for comparison (handle both "Downloading" and "download")
        norm_state = state
        if norm_state in _PHASE_STATES:
            norm_state = next(k for k, v in _PHASE_STATES.items() if v == norm_state)
        # Also check lowercase
        if norm_state not in ("Accepted", "Downloading", "Installing", "Verifying"):
            norm_state = state

        if state in ("Accepted", "Downloading"):
            # Restart execution from download phase
            from_version = stored.get("from_version", "0.0.0")
            started_at_str = stored.get("started_at")
            if started_at_str is not None:
                try:
                    started_at = _parse_utc(started_at_str)
                except (ValueError, TypeError):
                    started_at = self.clock()
            else:
                started_at = self.clock()
            self._execute(cmd, from_version=from_version, started_at=started_at,
                          announce_accepted=False)

        elif state in ("Installing", "Verifying"):
            # Go to Verifying phase (persist+publish), call executor.verify,
            # then Done succeeded or RolledBack VERIFY_FAILED on PhaseError.
            # First, persist+publish Verifying state
            verifying_state = {
                "correlation_id": correlation_id,
                "state": "Verifying",
                "target": target,
                "from_version": stored.get("from_version"),
                "started_at": stored.get("started_at"),
                "updated_at": _format_utc(self.clock()),
            }
            self._persist_and_publish_status(verifying_state)

            # Call executor.verify
            try:
                self.executor.verify(cmd)
                # Verify succeeded -> Done
                self._execute_done(correlation_id, stored.get("from_version"), stored)
            except PhaseError as e:
                if e.phase == "verify":
                    # Attempt rollback with the same outcome mapping:
                    # RolledBack + VERIFY_FAILED on rollback success;
                    # Failed + ROLLBACK_FAILED on rollback failure.
                    rollback_attr = getattr(self.executor, "rollback", None)
                    if callable(rollback_attr):
                        try:
                            rollback_attr(cmd, stored.get("from_version"))
                            # Rollback succeeded -> RolledBack + VERIFY_FAILED
                            self._execute_rolled_back_verify(correlation_id, stored, error_detail=e.detail)
                        except PhaseError as rollback_e:
                            # Rollback failed -> Failed + ROLLBACK_FAILED (both details preserved)
                            self._execute_failed(
                                correlation_id, "ROLLBACK_FAILED", stored,
                                error_detail=f"{e.detail}; {rollback_e.detail}")
                    else:
                        # Executor does not support rollback -> Failed + ROLLBACK_FAILED
                        self._execute_failed(
                            correlation_id, "ROLLBACK_FAILED", stored,
                            error_detail=f"{e.detail}; executor does not support rollback")
                else:
                    # Shouldn't happen, treat as failed
                    self._execute_failed(correlation_id, "UNKNOWN", stored, error_detail=e.detail)
            except CrashSimulation:
                # Propagate; no terminal publish here — reconcile will re-run on next boot
                raise

        # Other active states: just republished status above; nothing more to do.

    def _execute_done(self, correlation_id: str, from_version: str, stored: dict) -> None:
        """Persist Done state, publish status Done, publish result succeeded."""
        from_version = from_version or "0.0.0"
        target = stored.get("target", {})
        done_state = {
            "correlation_id": correlation_id,
            "state": "Done",
            "target": target,
            "from_version": from_version,
            "started_at": stored.get("started_at"),
            "result": {
                "outcome": "succeeded",
                "from_version": from_version,
                "to_version": target.get("version", from_version),
                "started_at": stored.get("started_at"),
                "finished_at": _format_utc(self.clock()),
                "duration_s": 0.0,
                "error_code": None,
                "error_detail": None,
            },
            "updated_at": _format_utc(self.clock()),
        }
        self.state_store.save(done_state)
        self._persist_and_publish_status(done_state)
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="succeeded",
            from_version=from_version,
            to_version=target.get("version", from_version),
            started_at=done_state["started_at"],
            finished_at=done_state["result"]["finished_at"],
        )
        self._validate_against_result(result_payload)
        self.publisher.publish_result(result_payload)

    def _execute_rolled_back_verify(self, correlation_id: str, stored: dict,
                                    error_detail: str = "verification failed") -> None:
        """Persist RolledBack state (from verify failure), publish status+result."""
        target = stored.get("target", {})
        fv = stored.get("from_version") or "0.0.0"
        rolled_back_state = {
            "correlation_id": correlation_id,
            "state": "RolledBack",
            "target": target,
            "from_version": fv,
            "started_at": stored.get("started_at"),
            "result": {
                "outcome": "rolled_back",
                "from_version": fv,
                "to_version": target.get("version", fv),
                "started_at": stored.get("started_at"),
                "finished_at": _format_utc(self.clock()),
                "duration_s": 0.0,
                "error_code": "VERIFY_FAILED",
                "error_detail": error_detail,
            },
            "updated_at": _format_utc(self.clock()),
        }
        self.state_store.save(rolled_back_state)
        self._persist_and_publish_status(rolled_back_state)
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="rolled_back",
            from_version=rolled_back_state["from_version"],
            to_version=rolled_back_state["target"].get("version", rolled_back_state["from_version"]),
            started_at=rolled_back_state["started_at"],
            finished_at=rolled_back_state["result"]["finished_at"],
            error_code="VERIFY_FAILED",
            error_detail=error_detail,
        )
        self._validate_against_result(result_payload)
        self.publisher.publish_result(result_payload)

    def _execute_failed(self, correlation_id: str, error_code: str, stored: dict,
                        error_detail: str = "internal error") -> None:
        """Persist Failed state, publish status+result."""
        target = stored.get("target", {})
        fv = stored.get("from_version") or "0.0.0"
        failed_state = {
            "correlation_id": correlation_id,
            "state": "Failed",
            "target": target,
            "from_version": fv,
            "started_at": stored.get("started_at"),
            "result": {
                "outcome": "failed",
                "from_version": fv,
                "to_version": target.get("version", fv),
                "started_at": stored.get("started_at"),
                "finished_at": _format_utc(self.clock()),
                "duration_s": 0.0,
                "error_code": error_code,
                "error_detail": error_detail,
            },
            "updated_at": _format_utc(self.clock()),
        }
        self.state_store.save(failed_state)
        self._persist_and_publish_status(failed_state)
        result_payload = self._build_result_payload(
            correlation_id=correlation_id, outcome="failed",
            from_version=failed_state["from_version"],
            to_version=failed_state["target"].get("version", failed_state["from_version"]),
            started_at=failed_state["started_at"],
            finished_at=failed_state["result"]["finished_at"],
            error_code=error_code,
            error_detail=error_detail,
        )
        self._validate_against_result(result_payload)
        self.publisher.publish_result(result_payload)