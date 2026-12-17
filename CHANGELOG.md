# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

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
