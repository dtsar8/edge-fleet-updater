"""Stage 2.4 rollback driver: real-install + rollback proof (driver half).

Run inside the repo-test container (see tests/rollback-lifecycle.sh):

    python3 tests/rollback_driver.py <repo_dir>

<repo_dir> is the freshly built signed APT repo directory; it must contain
edge-fleet-signing-key.asc (the driver only needs the key path there).

The repo already has the demo package installed at 1.0.0 (the core's
installed-version provider defaults to dpkg-query). The driver loads the
example update-command payload, mutates it to target the *broken* 1.1.0
demo package from the file:// repo, and hands it to AgentCore with the real
AptExecutor (agent.real_executor) wired as the command executor.

Expected flow: download 1.1.0 -> install it (its NOTE says "broken") ->
verify health check fails -> core rolls back to 1.0.0. Published: exactly
one result (outcome=rolled_back, error_code=VERIFY_FAILED) and a final
RolledBack status (never a Done status).

Stdlib + agent package only.
"""

import json
import shutil
import sys
import tempfile
from pathlib import Path

# Make the repository root importable (the agent package lives there).
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent.core import AgentConfig, AgentCore  # noqa: E402
from agent.real_executor import AptExecutor  # noqa: E402

HEALTH_COMMAND = "grep -qx healthy /usr/share/edge-fleet-demo-pkg/NOTE"
DEVICE_ID = "edge-sim-01"
TARGET_PACKAGE = "edge-fleet-demo-pkg"
TARGET_VERSION = "1.1.0"


def fail(message: str) -> None:
    """Print a FAIL line and exit 1."""
    print(f"FAIL: {message}")
    sys.exit(1)


class FakePublisher:
    """Duck-typed publisher double; records statuses and results.

    Pattern copied from tests/test_agent_core.py.
    """

    def __init__(self):
        self.statuses = []
        self.results = []

    def publish_status(self, status):
        self.statuses.append(status)

    def publish_result(self, result):
        self.results.append(result)


def find_repo_root(repo_dir: Path) -> Path:
    """Locate the repo root that hosts docs/contracts (the driver itself
    lives in the repo, but <repo_dir> may be a bare APT repo directory)."""
    for candidate in (repo_dir, REPO_ROOT):
        schema = candidate / "docs" / "contracts" / "schemas" / "update-command.schema.json"
        if schema.is_file():
            return candidate
    fail(f"could not locate docs/contracts/schemas (tried {repo_dir} and {REPO_ROOT})")


def load_command_payload(repo_dir: Path, root: Path) -> dict:
    """Load docs/contracts/examples/update-command.valid.json and mutate:
    target.version -> the broken 1.1.0, target.package -> the demo package,
    target.source -> the file:// repo. The correlation_id stays the fixed
    UUID from the example."""
    example_path = root / "docs" / "contracts" / "examples" / "update-command.valid.json"
    try:
        with open(example_path, "r") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"could not load {example_path}: {exc}")

    if not isinstance(payload, dict) or not isinstance(payload.get("target"), dict):
        fail(f"{example_path} is not a valid update-command payload")

    # correlation_id: keep the example's fixed UUID.
    payload["target"]["package"] = TARGET_PACKAGE
    payload["target"]["version"] = TARGET_VERSION
    payload["target"]["source"] = {
        "type": "apt",
        "repository_url": f"file://{repo_dir}",
    }
    # The example's deadline_at is a fixed date; reset it relative to now
    # so this test doesn't silently start failing once that date passes.
    from datetime import datetime, timedelta, timezone
    payload["target"]["deadline_at"] = (
        datetime.now(timezone.utc) + timedelta(days=7)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    return payload


def main(argv) -> None:
    if len(argv) < 2:
        fail("usage: rollback_driver.py <repo_dir>")
    repo_dir = Path(argv[1]).resolve()
    if not repo_dir.is_dir():
        fail(f"repo_dir does not exist: {repo_dir}")
    repo_key_path = repo_dir / "edge-fleet-signing-key.asc"
    if not repo_key_path.is_file():
        fail(f"missing signing key: {repo_key_path}")

    root = find_repo_root(repo_dir)
    payload = load_command_payload(repo_dir, root)
    schemas_dir = root / "docs" / "contracts" / "schemas"

    # Fresh state file (tempfile.mkdtemp per spec).
    state_dir = tempfile.mkdtemp(prefix="rollback-driver-state-")
    try:
        state_path = Path(state_dir) / "agent-state.json"

        config = AgentConfig(
            device_id=DEVICE_ID,
            state_path=state_path,
            schemas_dir=schemas_dir,
            supported_major=1,
            min_free_bytes=1,
            production_flag_path=None,
        )

        executor = AptExecutor(
            health_command=HEALTH_COMMAND,
            health_timeout_s=30,
            repo_key_path=repo_key_path,
            # reprepro keeps one version per distribution (verified
            # empirically), so the demo repo publishes 1.0.0 and 1.1.0 as
            # two suites; the client subscribes to both, which is what
            # keeps the previous version installable for rollback.
            apt_suites="bookworm-v100 bookworm-v110",
            use_sudo=False,
        )

        publisher = FakePublisher()

        # No installed_version_provider / disk override: the real defaults
        # (dpkg-query + real disk) are used; clock defaults to real UTC.
        core = AgentCore(config, publisher, executor=executor)
        core.handle_command(payload)

        # --- assertions ---
        if len(publisher.results) != 1:
            fail(f"expected exactly 1 result, got {len(publisher.results)}")
        result = publisher.results[0]
        if result.get("outcome") != "rolled_back":
            fail(f"result outcome must be 'rolled_back', got {result.get('outcome')!r}")
        if result.get("error_code") != "VERIFY_FAILED":
            fail(f"result error_code must be 'VERIFY_FAILED', got {result.get('error_code')!r}")
        if result.get("correlation_id") != payload.get("correlation_id"):
            fail("result correlation_id does not match the command correlation_id")

        states = [status.get("state") for status in publisher.statuses]
        if "RolledBack" not in states:
            fail(f"status states must include RolledBack, got {states}")
        if not states or states[-1] != "RolledBack":
            final = states[-1] if states else None
            fail(f"final status state must be 'RolledBack', got {final!r}")
        if "Done" in states:
            fail(f"status states must not include Done, got {states}")

        print("PASS rollback driver: broken 1.1.0 rolled back to 1.0.0")
    finally:
        shutil.rmtree(state_dir, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv)
