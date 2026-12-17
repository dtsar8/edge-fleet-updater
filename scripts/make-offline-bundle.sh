#!/usr/bin/env bash
# Package the signed repo built by build-signed-repo.sh into a single
# offline bundle (tarball) for USB/local-mirror delivery to air-gapped
# devices: pool + signed dists/ + exported public key + a top-level
# manifest with sha256 of every file plus a detached GPG signature over
# the manifest itself. See docs/adr/0003-signed-repo-and-offline-delivery.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST="$ROOT/dist"
REPO="$DIST/repo"
BUNDLE_DIR="$DIST/offline-bundle"
GNUPGHOME="$(mktemp -d)"
trap 'gpgconf --kill gpg-agent 2>/dev/null || true; rm -rf "$GNUPGHOME"' EXIT
export GNUPGHOME

if [[ ! -d "$REPO/dists" ]]; then
  echo "FAIL: $REPO not found — run scripts/build-signed-repo.sh first" >&2
  exit 1
fi

echo "== assemble offline bundle contents"
rm -rf "$BUNDLE_DIR"
mkdir -p "$BUNDLE_DIR"
cp -a "$REPO/pool" "$REPO/dists" "$REPO/edge-fleet-signing-key.asc" "$BUNDLE_DIR/"

echo "== manifest: sha256 of every bundled file"
# Exclude MANIFEST.sha256 itself: shell redirection truncates/creates the
# destination file before the subshell runs, so an unfiltered `find` would
# include a (then-empty) MANIFEST.sha256 in its own listing — a guaranteed
# self-check failure once the real content is written (verified empirically).
(cd "$BUNDLE_DIR" && find . -type f ! -name 'MANIFEST.sha256' -exec sha256sum {} \; | sort -k2) > "$BUNDLE_DIR/MANIFEST.sha256"

echo "== sign the manifest with a FRESH ephemeral key (bundle-transport signature,"
echo "   independent of the repo's own Release signature — catches corruption and"
echo "   dropped/swapped files in transit, NOT a replaced whole bundle: this key is"
echo "   shipped inside the bundle it signs, see ADR-0003 Decision 3 honest-limit note)"
cat > "$GNUPGHOME/keyparams" <<'EOF'
%no-protection
Key-Type: RSA
Key-Length: 4096
Key-Usage: sign
Name-Real: Edge Fleet Updater Offline Bundle Signing Key
Name-Comment: ephemeral, CI-only, never committed
Name-Email: ci@example.internal
Expire-Date: 0
%commit
EOF
gpg --batch --generate-key "$GNUPGHOME/keyparams"
BUNDLE_KEYID="$(gpg --list-secret-keys --with-colons | awk -F: '/^sec/ {print $5; exit}')"
[ -n "$BUNDLE_KEYID" ] || { echo "FAIL: could not determine the generated key's ID" >&2; exit 1; }
gpg --armor --export "$BUNDLE_KEYID" > "$BUNDLE_DIR/bundle-manifest-signing-key.asc"
gpg --local-user "$BUNDLE_KEYID" --armor --detach-sign --output "$BUNDLE_DIR/MANIFEST.sha256.asc" "$BUNDLE_DIR/MANIFEST.sha256"

echo "== tar the bundle"
tar -C "$DIST" -cf "$DIST/edge-fleet-offline-bundle.tar" offline-bundle
echo "Offline bundle: $DIST/edge-fleet-offline-bundle.tar"
