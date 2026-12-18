# Security, CRA and release notes

This document describes the security model of `edge-fleet-updater`. It maps
the implemented controls to the roadmap's security stage (2.6) and states
clearly which items are implemented, which are conceptual, and which are
deployment responsibilities.

## 1. Threat model (STRIDE, condensed)

| Threat | Asset | Control in this repository | Status |
|---|---|---|---|
| Spoofing an update command | update command on `fleet/v1/<id>/cmd/update` | MQTT mutual TLS: device certificates identify the client (`use_identity_as_username`), per-device ACL grants read only on the device's own cmd topic | Implemented and tested (`make test-mqtt-tls-acl`) |
| Spoofing status/result | status/result topics | Per-device ACL grants write only to the device's own `status`/`result`; operator verifies `correlation_id` | Implemented and tested |
| Tampering with a package | `.deb` in APT repo / offline bundle | GPG-signed `Release`, `Signed-By` keyring, detached manifest signature, `.deb` hash check | Implemented and tested (`make test-repo-trust`, `make test-offline-bundle`) |
| Replay / duplicate command | device state machine | `correlation_id` idempotency: duplicate deliveries never re-run an update | Implemented and tested (`make test-agent`) |
| Information disclosure | other devices' command topics | ACL read isolation between devices | Implemented and tested |
| Denial of service | fleet availability | staged rollout with error threshold stops the next wave; campaign journal enables resume after crash | Implemented (`make test-fleet-rollout`, `make test-fleet-campaign`) |
| Privilege escalation | device agent process | simulated executor by default; real apt executor is opt-in via `EDGE_FLEET_EXECUTOR=apt`; systemd unit runs the agent as a dedicated unprivileged user | Implemented (concept documented in ADR-0004) |
| Malicious insider / compromised signing key | release pipeline | Test keys generated fresh per run and never committed; gitleaks in CI; documented key rotation/revocation procedure | Implemented (ADR-0003) |

Not implemented here (deployment responsibility / out of scope of the
laptop demo): hardware Secure Boot enrolment, HSM-backed signing keys,
production CA lifecycle, network segmentation enforcement.

## 2. IEC 62443 zones and conduits (conceptual)

```
 Zone 1 — Operator / release
   operator CLI, signed APT repo, campaign journal
            |
            | conduit A: MQTT over TLS (mutual auth, ACL)
            v
 Zone 2 — Edge gateway (field devices)
   agent, state machine, signed package install, health-check rollback
            |
            | conduit B: signed APT / offline bundle (air-gapped USB)
            v
 Zone 3 — Package supply
   reprepro repo, signing key, manifest + detached signature
```

- **Conduit A** is the command/telemetry path. Confidentiality and integrity
  come from TLS; authorization comes from the per-device ACL.
- **Conduit B** is the package path. Integrity and authenticity come from
  GPG signatures; air-gapped devices use the signed offline bundle instead
  of network access.
- Zones are separated so a compromise of one device does not grant read
  access to another device's commands (verified by the ACL test).

## 3. CRA (Cyber Resilience Act) mapping

| CRA obligation | Evidence in this project |
|---|---|
| SBOM for the product | Generated in CI with Syft (`sbom` job) and attached to tagged releases |
| Vulnerability handling | Trivy scan in CI; security policy in `SECURITY.md`; dependency pinning in containers |
| Security updates without full replacement | MQTT command + signed APT package + automatic rollback; staged rollout prevents fleet-wide outage |
| No hardcoded credentials / keys | Gitleaks job; ephemeral test CA and GPG keys generated at test time |
| Documentation of updates | `CHANGELOG.md`, ADRs, this document |

The demo is not a CE-marked product; this mapping shows where the required
evidence would live in a real release pipeline.

## 4. Secure Boot chain of trust (concept, not implemented)

```
ROM (immutable root of trust)
  -> verifies bootloader signature
     -> verifies kernel + initramfs signature
        -> verifies rootfs / signed OS image (A/B slots)
           -> boot counter decremented; "commit" after successful health-check
              -> on failed health-check: boot the previous slot (rollback)
```

Key points: the root-of-trust key fused into the device cannot be changed
by a field update; a boot counter plus a commit step prevents a device from
being left with an unbootable image. RAUC/Mender/SWUpdate implement this
pattern; package-level rollback in this project is the weaker software-only
approach (see ADR-0002 and ADR-0004).

## 5. Security stage verification

- `make test-mqtt-tls-acl` — mutual TLS, ACL read/write isolation, no-cert rejection.
- `make gitleaks` — no committed secrets.
- `make test-repo-trust` / `make test-offline-bundle` — signed-package trust chain.
- CI `sbom` job — Syft SBOM artifact + Trivy scan on every push.
