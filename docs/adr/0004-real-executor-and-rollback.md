# ADR-0004: Real apt executor, privilege model, and rollback semantics

Status: accepted (stage 2.4)
Date: 2026-12-17

## Context

Stage 2.3's agent executed updates through a *simulated* executor (phases
advanced state; nothing was installed). Stage 2.4 replaces it, for
deployments that opt in, with a real apt-based executor and makes the
rollback path real: if the post-install health check fails, the previous
package version is reinstalled automatically. Two questions had to be
answered honestly rather than assumed:

1. The agent runs unprivileged (`DynamicUser=`); apt needs root. How much
   privilege does the real executor actually need, and how is it granted?
2. How does the previous version stay installable for rollback when the
   demo repository tool (`reprepro`, ADR-0003) keeps only the newest
   version per distribution?

## Decision 1: `AptExecutor` behind an env flag, simulated remains the default

`EDGE_FLEET_EXECUTOR=simulated|apt` (default `simulated`).
`agent/real_executor.py` (`AptExecutor`) implements the same executor
protocol as the simulated one — `download` / `install` / `verify` /
`rollback`, raising `PhaseError` with the contract's error codes
(`DOWNLOAD_FAILED`, `INSTALL_FAILED`, `VERIFY_FAILED`, `ROLLBACK_FAILED`)
— so the core state machine, dedup, and reconcile logic are unchanged:

- **download**: `apt-get update` against the operator/executor-provisioned
  signed source (an unprovisioned/`repository_url`-without-key setup is
  refused, see ADR-0003), or manifest-hash (+ signature, when the bundle
  carries one) verification for `offline_bundle`. Note the offline path is
  not self-contained in `install`: the operator must also provision an apt
  source pointing at the unpacked bundle (`file://` URI + that bundle's
  repo key) — the executor verifies bundle integrity in `download`, but
  `apt-get install` itself always resolves through configured sources.
- **install**: `apt-get install -y --no-install-recommends <pkg>=<version>`.
- **verify**: `dpkg-query` version must equal the target **and** the
  configured health command (`EDGE_FLEET_HEALTH_CMD`, run via
  `/bin/bash -lc` with `EDGE_FLEET_HEALTH_TIMEOUT_S`) must exit 0 within
  its timeout. "Installed" is not "working" — that distinction is the
  whole reason the `Verifying` phase exists.
- **rollback**: reinstall `<pkg>=<from_version>` with
  `--allow-downgrades` (or remove the package when there is no previous
  version), then re-check the version **and** the health command. A
  rollback whose health check still fails is `ROLLBACK_FAILED`, terminal
  `Failed` — the device is left in its last-known state and the result
  says so, rather than pretending recovery succeeded.

Core outcome mapping (unchanged contract): download failure → `Failed`
(nothing changed, nothing to restore); install/verify failure with a
previous version → attempt rollback → `RolledBack` (`rolled_back`,
original phase error code) or `Failed`/`ROLLBACK_FAILED`; fresh-install
install failure → `Failed` (nothing to restore).

## Decision 2: narrowly-scoped privilege, never a root agent

The agent itself stays `DynamicUser=` with an empty capability bounding
set (see `units/edge-fleet-agent.service`). `AptExecutor` applies
`sudo -n` to exactly the mutating commands — `apt-get update`,
`apt-get install/remove` (including the rollback downgrade), and `tee` of
its one deb822 sources file — and never to read-only ones (`dpkg-query`,
`sha256sum`, health command). In container/root test runs it executes
directly (`use_sudo` auto-resolution: sudo only when euid != 0 and sudo
exists).

**Explicitly not decided here, and not to be improvised later:** the
production grant mechanism. The intended shape is a narrowly-scoped
sudoers drop-in (or polkit rule / privileged helper) naming exactly those
commands and that one sources-file path — **not** `NOPASSWD: ALL`, not
running the whole agent as root, and not broadening the unit's sandbox.
Writing that sudoers rule is deployment work for the target image, tracked
as stage-hardening TODO in the unit file; the demo and CI paths run as
root in disposable containers where no grant is needed. Anyone enabling
`EDGE_FLEET_EXECUTOR=apt` on a real device without that grant gets a loud
`sudo: a password is required` failure surfacing as `INSTALL_FAILED`/
`DOWNLOAD_FAILED`, not a silent fallback to the simulated executor.

## Decision 3: keeping the previous version installable with `reprepro`

Empirically (not from documentation): `reprepro includedeb` keeps **only
the newest version per distribution** — adding 1.1.0 deletes 1.0.0 from
the pool and from `Packages`. Rollback via `apt-get install <pkg>=<from_version>`
then has nothing to install. For this demo repository the previous version
is kept installable by publishing **one distribution per version**
(`bookworm-v100`, `bookworm-v110`, …) and subscribing the client to all of
them (`Suites:` in the deb822 source, executor-configurable via
`EDGE_FLEET_APT_SUITES`). A production fleet repository would use a
repository tool/snapshot policy that retains ≥2 versions per package
(ADR-0002's retention rule); the per-version-distribution layout is the
honest `reprepro`-shaped equivalent for the demo and keeps both versions
independently signed (`Release`/`InRelease` per distribution).

## Decision 4: the rollback proof is a real apt lifecycle, not a mock

`tests/rollback-lifecycle.sh` + `tests/rollback_driver.py`
(`make test-rollback`, fully offline under `--network none`) build two
real demo `.deb`s (1.0.0 healthy / 1.1.0 broken, differing only in the
health-marker file content), publish them signed as above, install 1.0.0
for real, then drive the real `AgentCore` + `AptExecutor` at 1.1.0: the
install *succeeds*, verification fails on the health command, and the
agent must roll back — proven by `dpkg-query` reporting 1.0.0 again and
the marker file reading `healthy` again afterwards, not merely by the
published `RolledBack` status. Two environment traps were found while
building this and are documented in the test itself: docker's apt
path-excludes `/usr/share/doc/*` (a doc-dir health marker never reaches
the system — the marker lives in `/usr/share/<pkg>/`), and a future-dated
Debian mirror `InRelease` can make `apt-get update` fail the image build
(`bookworm-updates` is dropped in `Dockerfile.repo-test`).

## Consequences

- `EDGE_FLEET_EXECUTOR=apt` without Decision 2's grant fails loudly and
  safely (phase errors), never silently simulates.
- Package authors now have a real constraint: a version that must be
  rollback-able needs its predecessor kept installable (Decision 3's
  retention), and its health command must be meaningful — the demo's
  `grep -qx healthy` marker is a stand-in for a real service smoke check.
- Stage 2.5 (simulator + staged rollout) consumes this executor per
  simulated device; the privilege grant question returns there in
  container form (root in disposable containers, as in the test).
