#!/usr/bin/env bash
# Offline bundle lifecycle: verify the manifest signature + every file's
# sha256, then install the demo package from the bundle via a local
# file:// APT source with --network none (no network at all). Run inside
# a plain Debian container by `make test-offline-bundle`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

BUNDLE="dist/edge-fleet-offline-bundle.tar"
if [[ ! -f "$BUNDLE" ]]; then
  echo "FAIL: $BUNDLE not found — run scripts/make-offline-bundle.sh first" >&2
  exit 1
fi

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT
tar -C "$WORKDIR" -xf "$BUNDLE"
BDIR="$WORKDIR/offline-bundle"
# mktemp -d defaults to mode 0700; apt's update/install methods run under
# the unprivileged _apt user (APT::Sandbox::User), which cannot traverse
# into a 0700 root-owned directory at all — not a trust failure, a plain
# permission failure that apt reports identically (NO_PUBKEY), which made
# this look like a signing bug the first time. Verified empirically.
chmod -R o+rX "$WORKDIR"

echo "== verify the manifest signature (bundle-transport trust, independent of Release)"
GNUPGHOME="$(mktemp -d)"
trap 'gpgconf --kill gpg-agent 2>/dev/null || true; rm -rf "$GNUPGHOME" "$WORKDIR"' EXIT
export GNUPGHOME
gpg --import "$BDIR/bundle-manifest-signing-key.asc" >/dev/null 2>&1
gpg --verify "$BDIR/MANIFEST.sha256.asc" "$BDIR/MANIFEST.sha256"
echo "manifest signature verified: confirmed"

echo "== verify every file's sha256 against the signed manifest"
(cd "$BDIR" && sha256sum -c MANIFEST.sha256 --quiet)
echo "all bundle files match the signed manifest: confirmed"

echo "== install the demo package from the bundle, file:// URI, no network"
cat > /etc/apt/sources.list.d/edge-fleet-offline.sources <<EOF
Types: deb
URIs: file://$BDIR
Suites: bookworm
Components: main
Signed-By: $BDIR/edge-fleet-signing-key.asc
EOF
apt-get update -o Dir::Etc::sourcelist="sources.list.d/edge-fleet-offline.sources" -o Dir::Etc::sourceparts="-" >/tmp/apt-offline-update.log 2>&1 \
  || { echo "FAIL: apt-get update from the offline bundle (file://) should succeed without network" >&2; cat /tmp/apt-offline-update.log >&2; exit 1; }
apt-get install -y --no-install-recommends edge-fleet-demo-pkg >/tmp/apt-offline-install.log 2>&1 \
  || { echo "FAIL: apt-get install from the offline bundle should succeed without network" >&2; cat /tmp/apt-offline-install.log >&2; exit 1; }
dpkg -s edge-fleet-demo-pkg >/dev/null
echo "install from offline bundle (file://, no network): confirmed"

echo "== tampered bundle file is rejected by the manifest check before it ever reaches apt"
DEB_ON_DISK="$(find "$BDIR/pool" -name '*.deb' | head -n1)"
printf 'X' | dd of="$DEB_ON_DISK" bs=1 seek=50 count=1 conv=notrunc status=none
if (cd "$BDIR" && sha256sum -c MANIFEST.sha256 --quiet >/tmp/manifest-check.log 2>&1); then
  echo "FAIL: sha256sum -c must report the tampered file as failed" >&2
  exit 1
fi
grep -qi "FAILED" /tmp/manifest-check.log || { echo "FAIL: unexpected manifest-check output" >&2; cat /tmp/manifest-check.log >&2; exit 1; }
echo "tampered bundle file caught by manifest check: confirmed"

echo "PASS offline-bundle lifecycle"
