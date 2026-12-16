# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Stage 2.1: MQTT contract and ADRs — topic design (`fleet/v1/{device_id}/cmd/update|status|result`),
  JSON Schemas for update-command/status/result (`docs/contracts/schemas/`) with validated examples
  (`docs/contracts/examples/`, incl. an offline-bundle update command, `make test-contracts`),
  QoS/retained/LWT decisions and an `Idle` state amendment for device-published birth messages
  (`docs/adr/0001-topics-qos-retained.md`),
  the update state machine (`docs/contracts/state-machine.md`), and a rollback-strategy ADR
  choosing package-level (dpkg/apt) rollback for the MVP over A/B/RAUC/Mender/SWUpdate
  (`docs/adr/0002-rollback-strategy.md`)
