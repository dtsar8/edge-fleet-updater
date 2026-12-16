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

Stage 2.1 (contract & ADR, in progress): MQTT topic design, JSON Schemas for
command/status/result, QoS/retained/LWT decisions, update state machine, and
the rollback strategy. Schemas and examples live under `docs/contracts/` and
are validated in CI (`make test-contracts`).

Planned stages: signed APT repo + offline delivery (2.2), device agent (2.3),
operator CLI & fleet view (2.4+).

## Quick start (no hardware)

    make test-contracts   # validate contract examples against the JSON Schemas (needs python3-jsonschema)

Requirements: `python3` with the `jsonschema` package
(Debian/Ubuntu: `apt install python3-jsonschema`).

## Layout

| Path | Contents |
|---|---|
| `docs/contracts/` | MQTT contract: JSON Schemas (`schemas/`), examples (`examples/`), state machine |
| `docs/adr/` | Architecture Decision Records (topics/QoS/retained, rollback strategy) |
| `tools/` | Contract validation tooling |

## Licence

MIT — see `LICENSE`. Test data and documents in this repository are original.
