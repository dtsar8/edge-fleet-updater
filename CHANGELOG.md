# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Demo: `make demo` runs a broker, 10 simulated devices and one staged rollout with
  `compose.yaml`; `docs/demo/fleet-demo.cast` is an asciinema recording of it.
  `fleet/rollout.py` gains `--repository-url` (required for apt sources by the
  update-command schema).

### Changed

- fleet clients (status monitor, rollout controller, TLS tests) use the paho
  Callback API version 2; the deprecated version-1 warnings are gone.
- CI runs `make demo` in its own job, so the demo cannot break unnoticed.

### Fixed

- MQTT integration smoke test no longer depends on a calendar date: the example
  command's fixed `deadline_at` had passed and the agent correctly rejected it.
  The test now sets the deadline one hour ahead.

- Security stage (roadmap 2.6): MQTT mutual TLS + per-device ACL
  (`tests/test_mqtt_tls_acl.py`, `scripts/test-mqtt-tls-acl.sh`, Makefile
  target `test-mqtt-tls-acl`, CI step). Fresh test CA/client certs per run;
  read isolation between devices, write isolation, no-cert rejection.
  `docs/security.md` (STRIDE threat model, IEC 62443 zones/conduits, CRA
  mapping, Secure Boot concept) and ADR-0008. CI supply-chain job generates
  an SBOM with Syft and scans with Trivy; `release.yml` attaches the SBOM
  to tagged releases.
- Stage 2.8: campaign journal + resume/retry (`fleet/campaign.py`,
  `fleet/retry.py`). `CampaignJournal` is an append-only JSONL journal with
  atomic fsynced writes and an inspection CLI (`--list`/`--show`). `RetryPolicy`
  bounds retry attempts; only `failed`/`rolled_back`/`timeout` are retryable.
  `FleetOperator` gains `--campaign-id`/`--journal`/`--resume`/`--retry-failed`/
  `--max-attempts`/`--backoff`; resume skips devices already Done, retry targets
  only retryable outcomes, and every device result is journaled with its
  correlation_id. Tests: `tests/test_fleet_campaign.py` (9 tests),
  `scripts/test-fleet-campaign.sh`, Makefile target and CI step. ADR-0007.
- Stage 2.7: fleet operator (`fleet/operator.py`). `FleetOperator` combines
  `FleetStatusMonitor` (ADR-0006) and `RolloutController` (ADR-0005): waits for
  device snapshot, runs staged rollout, returns
  `OperatorResult(report, final_status, success)`. CLI supports `--devices` list
  or `@file`, `--waves/--error-threshold/--result-timeout`, and `--no-live` for
  non-interactive runs. Exit code 0 on full success, 1 if rollout stopped early
  or any device not `Done`.
- Stage 2.6: fleet status monitor (`fleet/status.py`). `FleetStatusMonitor`
  subscribes `fleet/v1/+/status` (retained, QoS 1) and `fleet/v1/+/result`
  (QoS 1) via a single paho client; maintains `dict[device_id, DeviceStatus]`
  under `threading.Lock+Condition`. Optional `device_ids` filter prevents
  retained messages from co-tenant tests polluting the snapshot.
  Result messages update `error_code` only when `correlation_id` matches the
  current status's correlation_id (stale-overwrite guard). Public API:
  `snapshot()`, `watch()`, `wait_devices()`, `print_table()` (ANSI colour for
  TTY), context manager, CLI with `--once`/`--json`/watch mode. Bug fixed before
  commit: `_handle_status` must filter by `_requested_device_ids`. ADR-0006.
- Stage 2.5: fleet simulator + staged rollout CLI (`fleet/simulator.py`,
  `fleet/rollout.py`). `FleetSimulator` spins up N in-process virtual devices
  sharing one Mosquitto broker; `RolloutController` publishes update commands in
  waves (configurable fractions, min 1 device each), collects results with per-wave
  timeout, and stops the next wave when `(Failed + RolledBack + Timeout) / wave_size
  > error_threshold`. Full `RolloutReport` with per-device outcome, error_code,
  correlation_id, and ASCII table print. Bugs found during integration and fixed
  before commit: paho reconnect must be disabled before simulator `stop()` so daemon
  threads don't contaminate the next test's broker; rollout controller must wait for
  SUBACK before publishing commands (race otherwise). Tests: happy path (10 devices
  all DONE), error-threshold stop (first device rolled_back → wave 0 error rate
  100% > 30% → next waves skipped), wave-split unit test. Runs in 3s. ADR-0005.
- Stage 2.4: real apt executor + rollback (`agent/real_executor.py`,
  `EDGE_FLEET_EXECUTOR=apt`, simulated executor remains the default) — real
  `apt-get update/install`, post-install verification (`dpkg-query` version +
  configurable health command with timeout), and automatic rollback to the
  previous version (`--allow-downgrades`, health re-checked afterwards) with
  `RolledBack`/`ROLLBACK_FAILED` outcomes per the contract. Narrowly-scoped
  privilege model documented (sudo only for mutating apt/tee commands; the
  production grant itself is deployment work, not shipped here). Proof:
  `make test-rollback` installs healthy demo 1.0.0 from the signed repo,
  updates to broken 1.1.0, fails verification, and rolls back — verified by
  installed version + health marker, fully offline. See
  `docs/adr/0004-real-executor-and-rollback.md` (incl. the discovery that
  `reprepro` keeps only the newest version per distribution, hence one
  distribution per version in the demo repo).
- Stage 2.3: device agent (`agent/core.py`, `agent/mqtt_transport.py`, `agent/main.py`,
  `units/edge-fleet-agent.service`, `config/edge-fleet-agent.conf`) — MQTT subscription
  to `fleet/v1/{device_id}/cmd/update` (QoS 1, persistent session), JSON-Schema validation
  of commands, prechecks (deadline, production flag, free disk, already-on-target,
  single-flight), the full update state machine with `correlation_id` idempotency
  (duplicates never re-run an update), and atomic persisted state so a reboot
  mid-update reconciles to the correct terminal state on restart. Executor is
  simulated at this stage (no real apt install yet; real install + rollback is
  stage 2.4) with env-based failure/crash injection for tests. 16 core unit tests
  (`make test-agent`) and a real-broker MQTT smoke test (`make test-agent-mqtt`,
  throwaway Mosquitto: birth `Idle` → `Accepted..Done` → succeeded result, retained
  `Done` delivered to a fresh subscriber) added, both wired into CI.
- Stage 2.2: signed APT repository + offline delivery — `scripts/build-signed-repo.sh`
  builds a `reprepro`-managed repo (`GPG`-signed `Release`/`InRelease`, fresh ephemeral
  test-only key generated per run, never committed) from a minimal demo `.deb`
  (`demo-package/`); `scripts/make-offline-bundle.sh` packages it into a USB/local-mirror
  bundle with its own manifest + detached signature. `tests/repo-trust-lifecycle.sh`
  (`make test-repo-trust`) proves correct-key install, wrong-key rejection and
  tampered-`.deb` rejection, fully offline (loopback only, `--network none`);
  `tests/offline-bundle-lifecycle.sh` (`make test-offline-bundle`) proves the bundle
  installs under real `--network none`. `make lint` (shellcheck) and `make gitleaks`
  (no committed secrets) added. See `docs/adr/0003-signed-repo-and-offline-delivery.md`
  for the trust-chain design, two empirically-found GnuPG/apt pitfalls (unattended key
  generation needs `%no-protection`; `GNUPGHOME` must not live under a bind-mounted
  path), and the key rotation/revocation procedure.
- Stage 2.1: MQTT contract and ADRs — topic design (`fleet/v1/{device_id}/cmd/update|status|result`),
  JSON Schemas for update-command/status/result (`docs/contracts/schemas/`) with validated examples
  (`docs/contracts/examples/`, incl. an offline-bundle update command, `make test-contracts`),
  QoS/retained/LWT decisions and an `Idle` state amendment for device-published birth messages
  (`docs/adr/0001-topics-qos-retained.md`),
  the update state machine (`docs/contracts/state-machine.md`), and a rollback-strategy ADR
  choosing package-level (dpkg/apt) rollback for the MVP over A/B/RAUC/Mender/SWUpdate
  (`docs/adr/0002-rollback-strategy.md`)
