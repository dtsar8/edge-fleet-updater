# ADR-0002: Rollback strategy

- **Status:** Accepted (clean-room portfolio demo, `edge-fleet-updater`)
- **Date:** 2026-12-16
- **Deciders:** Fleet platform / device agent owners
- **Related contracts:** `docs/contracts/state-machine.md`, `docs/contracts/schemas/{update-command,status,result}.schema.json`

## Context

`edge-fleet-updater` manages self-updates of Linux edge gateways in machinery
manufacturing (Maschinenbau). A fleet backend/operator publishes an update
command over MQTT; the device downloads a package from our own signed APT repo
(online) or a signed offline bundle on USB / local mirror (air-gapped),
applies it, verifies it, and reports progress/result over MQTT with a
`correlation_id`. The demo runs on a laptop: Docker Compose (Mosquitto, APT
repo, N simulated devices, operator CLI). The previous project
(`edge-device-baseline`) already ships a tested Debian `.deb` package with
conffile-preserving upgrades; this project must decide how rollback works when
an update fails verification or breaks the device.

Two delivery channels are in scope: online (signed APT repo, Release /
InRelease signatures) and offline (USB or local mirror, air-gapped). In both
channels the device-side operation is the same: fetch artifact, verify
authenticity, install with dpkg/apt, verify the result, report. The rollback
decision therefore has to fit the state machine defined in
`docs/contracts/state-machine.md`: the phases are Accepted -> Downloading ->
Installing -> Verifying -> Done, with terminal Failed / RolledBack, and the
result carries an `outcome` (`succeeded`, `failed`, `rolled_back`,
`rejected`) plus an `error_code`.

The options are evaluated against the MVP/demo constraints: the demo runs in
containers where A/B partitions and bootloader fallback cannot be exercised
honestly, the air-gapped offline path is simplest as "carry the two `.deb`s
plus a signature manifest on USB", and the fleet control plane is built on
MQTT (so options that duplicate it are disfavored).

## Options considered

| Option | Mechanism | Pros | Cons |
|---|---|---|---|
| **A. Package-level rollback (dpkg/apt)** | Previous `.deb` version kept in repo and on-device cache; on failure reinstall it via `apt install <pkg>=<previous>` or `dpkg -i <previous>.deb` | Reuses the proven `.deb` lifecycle, including conffile preservation; offline bundle = two `.deb`s + signature manifest on USB; simplest tooling | Maintainer-script side effects are not transactional (half-configured package; data migrations in postinst are one-way); no bootloader/kernel/initramfs consistency; downgrade of dependencies may conflict; power loss mid-install can leave a half-configured package in the dpkg database (recovery: `dpkg --configure -a`) |
| **B. A/B partition/system slot update (bootloader-level)** | Two rootfs slots; bootloader falls back to the previous slot | Atomic switch; old slot untouched; power-loss safe at the switch point | Double rootfs flash/storage; image-based release process, not package-based; device must run a specific bootloader layout; offline bundle = full image, not `.deb` |
| **C. RAUC** | Purpose-built A/B update framework: bundles with manifest+signatures, slot logic, bootloader integration | Adventure-grade atomicity + bootloader fallback; signed bundles fit offline USB; supports compressed images | Opinionated bundle model separate from APT `.deb` flow; learning curve; still needs A/B storage layout |
| **D. Mender** | Client-server OTA: A/B partitions, state machine, inventory/reporting, server backend | Mature state machine, inventory/reporting | Heavy server stack (own backend/DB); deployment model centered on Mender server/artifacts; overlaps the MQTT fleet control plane we are building; heavier demo on laptop |
| **E. SWUpdate** | Embedded update framework with Lua scripting and handlers | Scripting for handlers; HW revision compatibility handling | Image-centric; scripting power = footgun surface; separate ecosystem |

Prose summary: A and B share the dpkg/`.deb` root (A) and the image-based
root (B). B and C are stronger on real hardware but need A/B partitions and
bootloader integration, which the laptop container demo cannot exercise
honestly. D duplicates the MQTT control plane this project exists to build.
C and E carry an opinionated bundle/image ecosystem that is a learning cost
for a small maintenance team. For the MVP/demo the decisive factors are the
existing proven `.deb` lifecycle (portfolio continuity), container
testability, and the simple offline bundle (two `.deb`s plus a signed
manifest). The full trade-offs are in the table; the decision follows.

## Decision

Chosen: **Option A** (package-level rollback via dpkg/apt, with the previous
version retained in repo and on-device cache). This ADR decides the
rollback strategy for the MVP/demo (laptop docker compose: Mosquitto, APT
repo, N simulated devices, operator CLI); real hardware later (arm64
gateways) will re-evaluate the options in Triggers to revisit.

### Why Option A

1. **Portfolio continuity.** The previous project (`edge-device-baseline`)
   already ships a tested Debian `.deb` package with conffile-preserving
   upgrades (install -> upgrade preserves the conffile -> remove -> purge,
   lifecycle-tested). Option A reuses this proven lifecycle; no new image
   build pipeline is introduced.
2. **Demo runs in containers.** Real A/B partitions and bootloader fallback
   cannot be exercised honestly in the laptop docker compose demo. Package
   level rollback is fully testable there (dpkg in container), so the
   rollback behavior can be verified in CI and in the demo instead of only
   being argued.
3. **Air-gapped offline bundle for dpkg is just "carry the two `.deb`s plus
   a signature manifest on USB".** The device already has dpkg; the only
   requirement is that the previous version is present (repo or USB
   payload). This keeps the offline path a plain file copy plus signature
   verification, with no bundle format, bootloader, or slot tooling.
4. **Failure modes of A are mitigated contractually** (below), which is
   required for the state machine to produce honest terminal outcomes:
   verification gates the Done transition, failed verification triggers an
   automatic rollback, and the downgrade path is a tested, documented
   operation rather than a hope.

### Contractual mitigations (required by the state machine)

- The `Verifying` phase runs a health check before `Done`: installed
  version == target via `dpkg-query`, plus a service smoke check. Only
  when both pass does the operation reach `Done`.
- On verify failure, the updater automatically reinstalls the previous
  version -> terminal state `RolledBack`, result `outcome=rolled_back`,
  with the phase's error code (`VERIFY_FAILED` or `INSTALL_FAILED`).
- Data migrations in postinst must be backward-compatible and idempotent
  (contract consequence for future packages), because rollback
  reinstalls the previous version on top of a possibly half-migrated
  system.
- Power loss mid-install has a documented recovery procedure: `dpkg
  --configure -a`, then reinstall the previous version (boot reconcile per
  the state machine).
- Rollback reinstalls the previous version with the same explicit-version
  mechanism as the downgrade path (`apt install <pkg>=<previous>` or
  `dpkg -i <previous>.deb`); conffile handling stays with dpkg, as during
  the upgrade.

### Non-goals and limits of A

- A does **not** protect against bad kernel/bootloader/initramfs updates
  (none shipped in MVP — only the application `.deb`).
- A does **not** survive a broken pin/base-system change (a downgrade may
  conflict with dependency changes).
- The downgrade path must be tested per release: the repo keeps >= 2
  versions of each managed package, and apt pinning/allow-downgrades is
  documented.

## Signed offline bundle (stage 2.2)

- **Format.** The offline bundle on USB is a directory of `.deb` files plus
  a `manifest.json`.
- **Manifest.** Per package entry: `package`, `version`, `arch`, `sha256`
  of the `.deb`; plus `previous_version` for rollback (the version to
  restore if the target update fails verification). The manifest is a
  single JSON document signed with GPG (detached signature over the
  manifest file).
- **Device verification (before any dpkg command).** The device verifies
  the manifest GPG signature and every `.deb` sha256 and architecture
  against the manifest. Nothing is installed before this passes.
- **Ordering.** The manifest and all `.deb` files are verified before any
  dpkg command runs; a failure at any point aborts the operation with no
  install (never a partial install).
- **Failure handling.** Signature or checksum failure => state `Failed`,
  error code `DOWNLOAD_FAILED`; no install is attempted; never a partial
  install.
- **Online path.** A signed APT repo (Release/InRelease) is the equivalent
  trust anchor; the same manifest semantics (package, version, arch,
  sha256, previous_version) are provided via repo metadata.

## Rollback decision inputs

The following inputs decide the status/result pair for a rollback attempt
and must be recorded for every terminal outcome.

- `outcome=rolled_back` vs `outcome=failed` distinction: `rolled_back` =
  the previous version was restored (state `RolledBack`); `failed` = no
  safe restore (state `Failed`).
- Error codes: `VERIFY_FAILED` = post-install verification failed; if the
  rollback then succeeds the result is `rolled_back` (error code
  `VERIFY_FAILED` or `INSTALL_FAILED`); if the rollback itself fails the
  result is `failed` with error code `ROLLBACK_FAILED`.
- Rollback itself failed => the device leaves the gateway in last-known
  state, reports via status/result, and requires a service visit (runbook
  territory).
- `correlation_id` ties it together: dedup/idempotency key; rollback runs
  under the same correlation_id; backend persists by correlation_id; every
  terminal status/result for the operation carries that correlation_id,
  so duplicates re-publish the cached terminal result.

## Consequences

The following checklist is the concrete contract for later stages:

- Repo retention policy: repo keeps >= current + previous version of each
  managed package (the previous version remains installable for the
  downgrade path).
- On-device `.deb` cache retention: keep the previous version cached until
  the successor update is Done; concrete rule: for each package the
  device retains the installed version plus the immediately previous
  version, and the previous version's `.deb` is removed once the
  successor (newly installed) version reaches state Done.
- Downgrade test in CI per release: exercise the rollback path (`apt
  install <pkg>=<previous>` or `dpkg -i <previous>.deb`).
- postinst idempotency + backward-compatible data rule: future packages
  must ship maintainer scripts that are idempotent and backward-compatible
  with the previous version.
- No kernel/bootloader packages in MVP scope.

## Triggers to revisit

- When real arm64 hardware with A/B layout arrives, re-evaluate Option C
  (RAUC) as the preferred upgrade path; D (Mender) is rejected for MVP
  because it duplicates the MQTT control plane this project exists to
  build; E is rejected for the same reason (image-centric, separate
  ecosystem).
- Later stage stack: SBOM/vuln scanning libraries (e.g. Syft/Trivy) are
  separate.
