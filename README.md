# edge-fleet-updater

Fleet updates for Linux edge gateways in machinery manufacturing (Maschinenbau):
devices update themselves on an MQTT command, packages come from our own signed
APT repository (online) or a signed offline bundle (USB / local mirror,
air-gapped), and the result is reported back over MQTT keyed by `correlation_id`.
Everything runs on a laptop for the demo: `docker compose` brings up Mosquitto,
the APT repository, N simulated devices and an operator CLI.

Built on top of the proven basics from
[`edge-device-baseline`](https://github.com/dtsar8/edge-device-baseline)
(systemd units, watchdog, lintian-clean `.deb` lifecycle). This project adds
the fleet control plane on top of that baseline.

> **Clean-room project.** Everything here is written from scratch against public
> documentation and standards. Device names are generic (`edge-sim-01`), addresses
> are from RFC 5737 (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`), domains
> are `*.example.internal`, UUIDs in examples are fixed documentation values.
> No employer code, names, topics, keys or operational data are used or reproduced.

## Status

Stage 2.1 (done): MQTT topic design, JSON Schemas for command/status/result,
QoS/retained/LWT decisions, update state machine, and the rollback strategy.
Schemas and examples live under `docs/contracts/` and are validated in CI
(`make test-contracts`).

Stage 2.2 (done): a GPG-signed demo APT repository (`reprepro`, ephemeral
test-only key generated fresh on every build — never committed) and a signed
offline-delivery bundle (USB/local mirror, air-gapped) with its own
manifest + detached signature. Client trust is `Signed-By` (not the
deprecated global `apt-key`): a correctly-signed repo installs, a repo
signed by an untrusted key is rejected, and a `.deb` tampered with after
signing fails its hash check — all exercised end to end, including the
offline bundle installing under `--network none` (no network at all). See
`docs/adr/0003-signed-repo-and-offline-delivery.md` for the trust-chain
design and the key rotation/revocation procedure.

Stage 2.3 (done): the device agent — a systemd service (`units/edge-fleet-agent.service`,
`agent/`) that subscribes to its `cmd/update` topic, validates commands against the
JSON Schemas, runs prechecks (deadline, production/maintenance flag, free disk space,
already-on-target, single-flight), executes the update state machine with
`correlation_id` idempotency (duplicate deliveries never re-run an update), and
persists its operation state atomically so that after a reboot mid-update it
reconciles and reports the correct terminal state for the original operation.
Honest scope note: at this stage the executor is **simulated** — the
download/install/verify phases do not yet perform a real apt install (that, plus
real rollback, is stage 2.4); failure/crash injection via environment variables
exists precisely so the failure paths can be tested end to end. Verified by 16
core unit tests (`make test-agent`: happy path, duplicates, invalid schema, no disk
space, deadline, production flag, single-flight, crash + reboot reconcile,
verify-failure rollback) and a real-broker MQTT smoke test (`make test-agent-mqtt`:
birth `Idle` → `Accepted..Done` → succeeded result, retained `Done` status).

Stage 2.5 (done): fleet simulator (`fleet/simulator.py`) + staged rollout CLI
(`fleet/rollout.py`, `python3 -m fleet.rollout --devices edge-sim-00..09 …`) — N
in-process virtual devices sharing one Mosquitto broker; canary → wave → full
rollout with configurable wave fractions and an automatic stop when the error
rate (Failed + RolledBack + Timeout / wave size) exceeds a threshold; full
per-device report (outcome, error_code, correlation_id). Two bugs found during
integration testing and fixed before commit: `FleetSimulator._stop()` must disable
paho reconnect before `disconnect()` so daemon threads don't contaminate the next
test's broker; `RolloutController` must wait for SUBACK before publishing commands
so no result is missed. See `docs/adr/0005-staged-rollout.md`.

Stage 2.6 (done): live fleet status monitor (`fleet/status.py`). `FleetStatusMonitor`
subscribes to retained `fleet/v1/+/status` and `fleet/v1/+/result` via a single paho
client, maintaining an in-memory snapshot (`dict[device_id, DeviceStatus]`) under a
`threading.Condition`. Provides `snapshot()`, `watch(callback)`, `wait_devices()`, and
`print_table()` (ANSI colour for TTY). CLI mode: `python3 -m fleet.status --broker …
[--once|--json|watch]`. Bug fixed: `_handle_status`/`_handle_result` must filter by
requested device IDs to prevent retained messages from co-tenant tests polluting the
snapshot. ADR-0006.

Stage 2.7 (done): fleet operator (`fleet/operator.py`) combines the status monitor
and staged rollout controller into one CLI workflow
(`python3 -m fleet.operator --package ... --version ... --source-url ... --devices ...`).
It returns a final per-device snapshot plus rollout report and exits non-zero when a
rollout stops early or any device is not `Done`.

Security stage (done, roadmap 2.6): mutual TLS + per-device ACL on the
test broker (`make test-mqtt-tls-acl`), SBOM (Syft) and Trivy scan in CI,
and release SBOM attachment via `release.yml`. Threat model, IEC 62443
zones/conduits, CRA mapping and the Secure Boot concept are in
`docs/security.md`; decisions in ADR-0008.

Stage 2.8 (done): campaign journal + resume/retry (`fleet/campaign.py`,
`fleet/retry.py`). `CampaignJournal` is an append-only JSONL journal (atomic
fsynced writes) recording each device's terminal outcome with its
`correlation_id`; inspect it with `python3 -m fleet.campaign --journal PATH
[--list|--show CAMPAIGN_ID]`. `FleetOperator` gains `--campaign-id/--journal/
--resume/--retry-failed/--max-attempts/--backoff`: `--resume` skips devices
already Done, `--retry-failed` retries only failed/rolled_back/timeout devices,
and every outcome is appended to the journal. ADR-0007.

Stage 2.4 (done): a real apt executor (`agent/real_executor.py`, selected with
`EDGE_FLEET_EXECUTOR=apt`; simulated remains the default) — real
`apt-get update/install`, a post-install health check (`dpkg-query` version +
configurable health command with timeout), and automatic rollback to the
previous version on verification failure (`RolledBack`, or `Failed`/
`ROLLBACK_FAILED` if the rollback itself fails). Proven by a real apt lifecycle
test (`make test-rollback`, fully offline): install healthy 1.0.0, update to a
broken 1.1.0 whose health check fails, and the agent rolls back to 1.0.0 —
verified by the installed version and health marker afterwards, not just by the
published status. Privilege model and the `reprepro` multi-version retention
discovery (one distribution per version) are recorded in
`docs/adr/0004-real-executor-and-rollback.md`.

Planned stages: fleet simulator + staged rollout/operator CLI (2.5).

Achieved results: staged rollout demo completes 10/10 devices (`make demo`, recorded in
`docs/demo/fleet-demo.cast`); CI runs six jobs including the demo gate, SBOM generation
(Syft) and vulnerability scanning (Trivy); release `v1.0.0` carries the SBOM artifact.

## Demo (no hardware, one command)

    make demo

Starts a Mosquitto broker, 10 simulated devices and one staged rollout (10 % canary, then 50 %, then 100 %) with `docker compose`. The rollout prints a per-device table and exits when it finishes; the other services are stopped. Recording: `docs/demo/fleet-demo.cast` (play with `asciinema play docs/demo/fleet-demo.cast`). The demo broker allows anonymous clients: it is for laptops only.

Selected results and methods: [docs/HIGHLIGHTS.md](docs/HIGHLIGHTS.md).

## Quick start (no hardware)

    make test-contracts     # validate contract examples against the JSON Schemas (needs python3-jsonschema)
    make test-agent         # device-agent core unit tests (dockerized python)
    make test-agent-mqtt    # real-broker MQTT smoke test (throwaway Mosquitto)
    make test-rollback      # real apt install of broken 1.1.0 -> health-check fail -> rollback to 1.0.0
    make test-fleet-rollout # 10-device in-process sim: canary -> wave -> full, stops on error threshold
    make lint                # shellcheck every script (dockerized)
    make gitleaks            # scan for committed secrets (dockerized)
    make repo                # build the signed demo APT repo (fresh ephemeral GPG key)
    make offline-bundle      # package the signed repo into a USB/local-mirror bundle
    make test-repo-trust     # install/reject lifecycle: correct key / wrong key / tampered .deb
    make test-offline-bundle # install the offline bundle with --network none

Requirements: Docker. For `make test-contracts`: `python3` with the
`jsonschema` package (Debian/Ubuntu: `apt install python3-jsonschema`).

## Layout

| Path | Contents |
|---|---|
| `docs/contracts/` | MQTT contract: JSON Schemas (`schemas/`), examples (`examples/`), state machine |
| `docs/adr/` | Architecture Decision Records (topics/QoS/retained, rollback strategy, signed repo/offline delivery, real executor/privilege model) |
| `tools/` | Contract validation tooling |
| `agent/` | Device agent: core state machine (`core.py`), MQTT transport (`mqtt_transport.py`), entry point (`main.py`) |
| `fleet/` | Fleet simulator, staged rollout controller, status monitor, operator CLI, campaign journal and retry policy |
| `demo/` + `compose.yaml` | One-command demo (`make demo`): broker, 10 simulated devices, staged rollout |
| `units/` | systemd unit for the device agent |
| `config/` | Example agent configuration (`edge-fleet-agent.conf`, installed as `/etc/edge-fleet-updater/agent.conf`) |
| `repo/` | `reprepro` configuration template for the signed demo APT repo |
| `demo-package/` | Minimal demo `.deb` source used to exercise the signed repo (not a real deliverable) |
| `scripts/` | Repo-build and offline-bundle scripts (`build-signed-repo.sh`, `make-offline-bundle.sh`) |
| `tests/` | Repo-trust and offline-bundle lifecycle tests |

## Licence

MIT — see `LICENSE`. Test data and documents in this repository are original.
