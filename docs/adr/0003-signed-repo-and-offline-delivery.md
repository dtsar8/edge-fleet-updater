# ADR-0003: Signed APT repository, offline bundle, and key rotation

Status: accepted (stage 2.2)
Date: 2026-12-17

## Context

An update command points a device at either an online APT repository or an
offline bundle (USB/local mirror). Without a verified signature chain,
"install whatever this URL/USB stick says" is remote code execution by
anyone who can host the URL, intercept the connection, or hand a technician
a tampered USB stick. This ADR decides what is signed, how a client trusts
it, how the offline path carries the same guarantee without network, and how
to rotate or revoke a compromised key — including on devices that may never
be reachable again over the network.

## Decision 1: `reprepro`, not `aptly`

| Criterion | `reprepro` | `aptly` |
|---|---|---|
| Model | Thin wrapper around the actual APT repository format (`Packages`/`Release`/`InRelease`), one Berkeley-DB state dir | Its own mirror/snapshot/publish model with extra abstraction layers |
| Footprint | Single Debian package, no daemon | Single static binary, heavier feature surface (mirroring, snapshots) we do not need for a demo repo |
| Fit for this stage | Exactly "build a signed repo from local `.deb`s" — nothing else needed | Solves a bigger problem (repo mirroring/snapshot lifecycle) than stage 2.2 asks for |

Decision: `reprepro` (`scripts/build-signed-repo.sh`), configured via
`repo/conf/distributions.template` (`Architectures: amd64 arm64` —
**`all` must not be listed**: `reprepro` rejects it as a distribution
architecture and handles `Architecture: all` packages automatically;
verified empirically, the obvious-looking config fails the build).

## Decision 2: what is actually signed, and how a client trusts it

APT's trust chain has exactly two signed objects, both produced by
`reprepro`:

- **`dists/<suite>/Release`** (cleartext) is detached-signed as
  **`Release.gpg`**, and also published as a single clearsigned
  **`InRelease`** file (modern `apt` prefers `InRelease`; both exist here).
- `Release`/`InRelease` lists every `Packages`/`Packages.gz` file's
  **sha256 and size**. `Packages` in turn lists every `.deb`'s own
  **sha256 and size**.

So the signature does not cover `.deb` files directly — it covers
`Release`, which covers `Packages`, which covers the `.deb`s. Changing one
byte anywhere in that chain breaks a hash further up, which is exactly what
`tests/repo-trust-lifecycle.sh`'s tampering test demonstrates: flipping one
byte in an already-indexed `.deb` does **not** break the signature (the
signed `Release`/`Packages` files are untouched on disk), but `apt-get
install` independently re-hashes the downloaded `.deb` and refuses it with
`Hash Sum mismatch` — the signature's job is "this index is authentic",
the per-file hash's job is "this exact file is what the authentic index
said it would be".

**Client trust is `Signed-By`, not `apt-key` and not `[trusted=yes]`.**
`apt-key` is deprecated (global, ambient trust for every repo); `signed-by
<path-to-key>` in a deb822 `.sources` file scopes trust to this one
repository's key only. Verified empirically (`tests/repo-trust-lifecycle.sh`):

- Correct key, `Signed-By` set → `apt-get update` + `install` succeed.
- A **different, unrelated** key in `Signed-By` → `apt-get update` reports
  `NO_PUBKEY <keyid>` and refuses to adopt the new (correctly-signed, but
  by a key the client was never told to trust) index; with no prior cached
  index for this repo, `apt-get install` then cannot find the package at
  all. (`apt-get update`'s own exit code is **not** reliable evidence here:
  it logs the failure as a `W:` warning and still exits 0 — "old indices
  used instead" — unless every configured source fails and `--error-on=any`
  is passed. The test asserts on the log content and on the subsequent
  `install` failure instead of the `update` exit code; this was the opposite
  of my first assumption, verified by actually running it.)
- Correctly-signed repo, but the `.deb` byte-tampered on disk after signing
  → `apt-get install` fails with `Hash Sum mismatch`.

## Decision 3: offline bundle format and its own, independent signature

The bundle (`scripts/make-offline-bundle.sh`) is a tarball of:
`pool/`, `dists/` (both exactly as `reprepro` produced them — a technician
could point `apt` straight at the unpacked bundle directory with a
`file://` URI and nothing else changes), the repo's own exported public
key (`edge-fleet-signing-key.asc`), a **manifest** (`MANIFEST.sha256`: sha256
of every bundled file), and a **detached signature over the manifest**
(`MANIFEST.sha256.asc`) made with a **second, bundle-only ephemeral key**
(`bundle-manifest-signing-key.asc`, also shipped in the bundle).

**Why a second key instead of reusing the repo's own `Release` signature
as the only check:** the manifest signature protects the *delivery
artifact* (did this USB stick/tarball arrive intact, as a whole, including
the exported public key itself?) independently of whether the repo's
internal `Release` signature chain is also intact. A corrupted/truncated
tar, or a file dropped from the bundle in transit, is caught
by the manifest check *before* `apt` is ever invoked — `tests/offline-bundle-lifecycle.sh`
verifies the manifest signature, then every file's hash, and only then
runs `apt-get update`/`install` with `--network none` (no network
whatsoever) against a `file://` source; a file tampered with after
bundling is caught by `sha256sum -c` directly, without needing `apt` to
notice anything.

**Honest limit of this signature (flagged in review, worth stating
plainly):** `bundle-manifest-signing-key.asc` is shipped *inside the same
bundle* it authenticates. That makes this a **corruption/integrity**
check, not an **adversarial tamper-resistance** check: an attacker able to
replace the whole bundle (a malicious USB stick, a compromised mirror) can
replace the manifest, re-sign it with their own freshly-generated key, and
ship that key alongside — the verification step above would pass, because
nothing in it is pinned to anything outside the bundle itself. What this
design *does* defend against is accidental corruption, partial transfers,
and a dropped/swapped file within an otherwise-genuine bundle — real,
common failure modes for a tarball that travelled through a USB stick. Real
adversarial trust for the offline path has to come from the same place
production trust always comes from for offline media: the `edge-fleet-signing-key.asc`
fingerprint being pinned on the device *out of band* (shipped with the
device at provisioning, not read back out of the same bundle being
verified) — see Decision 5.

## Decision 4: keys are always test-only, generated fresh, never committed

Both `scripts/build-signed-repo.sh` and `scripts/make-offline-bundle.sh`
generate a **brand-new ephemeral GPG key per run** (`GNUPGHOME` is a fresh
`mktemp -d`, cleaned up on exit) and never write a private key under the
repository tree; only the exported *public* key ends up in `dist/`
(gitignored) — nothing GPG-related is ever committed. Two things were
found only by actually running this, not from documentation:

1. `gpg --batch --quick-generate-key` needs a pinentry even for an
   unprotected key, and fails `Inappropriate ioctl for device` with no TTY
   (any non-interactive container/CI run). The unattended-safe path is a
   batch parameter file with **`%no-protection`** (`gpg --batch
   --generate-key <paramfile>`) — no pinentry involved at all.
2. `GNUPGHOME` must **not** live under a bind-mounted path in this
   environment: files written there by the container's root process were
   observed to report a different owning uid than the writing process
   (`stat` showed uid 1000 for files `mkdir`'d by uid 0), which makes
   `gpg-agent` refuse to start (`unsafe ownership`) — a hard failure, not
   just the warning text suggests. `GNUPGHOME` is a container-local
   `mktemp -d` (not under `/repo`); only the finished repo/bundle under
   `dist/` is written back through the bind mount.

## Decision 5: key rotation and revocation (including offline devices)

**Routine rotation** (no compromise): generate a new signing key,
re-sign the repo with it going forward, and distribute the new public key
to clients *before* the cutover — either as a normal package update to the
keyring package/conffile (online fleet), or for air-gapped devices, as data
carried by a bundle whose `Release`/manifest is still signed by the
*currently-trusted* key, so the new key's authenticity rides on the
device's already-established trust rather than on the bundle vouching for
itself (see Decision 3's honest-limit note on that distinction). Overlap
window: keep the old key valid in `Signed-By` material until telemetry
confirms every reachable device has adopted the new key, then retire it.

**Revocation of a compromised key is the harder case, and the asymmetry
matters:** an online device can be told "stop trusting key X" by a new,
differently-signed command/config push. An **air-gapped device that only
ever receives offline bundles** cannot be reached out-of-band at all if
the only channel it trusts is the compromised key. Mitigations, layered:

1. **Never ship only one trusted key.** The client's `Signed-By` material
   should be a small keyring (current + next key), so a revocation can be
   pre-staged: the *next* key is already trusted before it is ever used to
   sign anything, so revoking the current key does not strand the device.
2. **Out-of-band revocation for truly air-gapped devices is inherently a
   physical-access problem**, not a cryptographic one: a technician visit
   with a USB stick carrying a pre-staged next-key trust update is the only
   way to reach a device whose *only* trusted channel used the compromised
   key and which has no other trust anchor at all. This is a real,
   documented limitation of the offline-bundle model, not something this
   ADR can engineer away — it is the reason Decision 5's "ship the next key
   before you need it" rule exists.
3. A GPG revocation certificate exists for every generated key
   (`gpg --batch --generate-key` creates one automatically under
   `$GNUPGHOME/openpgp-revocs.d/`) but is only useful to **online**
   consumers who check revocation status against a keyserver/CRL-like
   source — out of scope for this offline-first design, and not relied on
   here as the primary mitigation.

## Consequences

- `tests/repo-trust-lifecycle.sh` and `tests/offline-bundle-lifecycle.sh`
  are the executable form of Decisions 2–3; both run under
  `docker run --network none` (`Dockerfile.repo-test` bakes in every tool
  needed so no package install is ever required at test time — only at
  image-build time), which also means the repo-trust test exercises real
  signature verification without depending on the test runner having real
  internet access.
- No private key, test or otherwise, is ever present in a git commit;
  `dist/` (all generated repo/bundle/key output) is gitignored.
- A future CI job should run `gitleaks` (or an equivalent secret scanner)
  over the repository as a second line of defence, independent of this
  ADR's "never write a key under the repo tree" discipline.
- Stage 2.3's device agent consumes this repo/bundle as the trusted
  source for whatever `target.source.type` (`apt`/`offline_bundle`) the
  update command specifies (`docs/contracts/schemas/update-command.schema.json`).
