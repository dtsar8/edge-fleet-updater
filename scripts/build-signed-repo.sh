#!/usr/bin/env bash
# Build a demo .deb, generate an EPHEMERAL GPG signing key (test-only, never
# committed, fresh on every run), and assemble a reprepro-managed, GPG-signed
# APT repository under dist/repo/. See docs/adr/0003-signed-repo-and-offline-delivery.md
# for why: without a signature chain, "apt install" from this repo would be
# remote code execution by anyone who can intercept or host the repo URL.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST="$ROOT/dist"
REPO="$DIST/repo"
# GNUPGHOME deliberately lives OUTSIDE the (possibly bind-mounted) repo tree:
# verified empirically that this container's bind mounts report every file
# as owned by a fixed uid regardless of which uid actually created it inside
# the container, which makes gpg-agent refuse to start ("unsafe ownership")
# the moment GNUPGHOME sits under a bind-mounted path. A container-local
# temp directory does not have this problem.
GNUPGHOME="$(mktemp -d)"
trap 'gpgconf --kill gpg-agent 2>/dev/null || true; rm -rf "$GNUPGHOME"' EXIT

rm -rf "$DIST"
mkdir -p "$REPO/conf"
chmod 700 "$GNUPGHOME"
export GNUPGHOME

echo "== build demo .deb"
dpkg-deb --build --root-owner-group "$ROOT/demo-package" "$DIST/edge-fleet-demo-pkg_1.0.0_all.deb"

echo "== generate ephemeral signing key (test-only, this run only)"
# %no-protection: no passphrase/pinentry, so this runs unattended in CI with
# no TTY. --quick-generate-key needs a pinentry even for an empty passphrase
# (fails "Inappropriate ioctl for device" with no TTY); a batch parameter
# file with %no-protection is the correct unattended path (verified
# empirically in a plain, non-interactive container).
cat > "$GNUPGHOME/keyparams" <<'EOF'
%no-protection
Key-Type: RSA
Key-Length: 4096
Key-Usage: sign
Name-Real: Edge Fleet Updater Test Signing Key
Name-Comment: ephemeral, CI-only, never committed
Name-Email: ci@example.internal
Expire-Date: 0
%commit
EOF
gpg --batch --generate-key "$GNUPGHOME/keyparams"
KEYID="$(gpg --list-secret-keys --with-colons | awk -F: '/^sec/ {print $5; exit}')"
[ -n "$KEYID" ] || { echo "FAIL: could not determine the generated key's ID" >&2; exit 1; }
echo "ephemeral keyid: $KEYID"

echo "== render reprepro config for this key"
sed "s/__KEYID__/$KEYID/" "$ROOT/repo/conf/distributions.template" > "$REPO/conf/distributions"

echo "== include package and sign (Release + InRelease)"
reprepro -b "$REPO" includedeb bookworm "$DIST/edge-fleet-demo-pkg_1.0.0_all.deb"

echo "== export public key (safe to distribute; private key stays in \$GNUPGHOME)"
gpg --armor --export "$KEYID" > "$REPO/edge-fleet-signing-key.asc"

echo "== manifest + checksums (for the offline bundle, see scripts/make-offline-bundle.sh)"
(cd "$REPO" && find . -type f ! -name 'MANIFEST.sha256' -exec sha256sum {} \; | sort -k2) > "$REPO/MANIFEST.sha256"

echo "keyid=$KEYID" > "$DIST/keyid.env"
echo "Repo built at $REPO (keyid $KEYID)"
