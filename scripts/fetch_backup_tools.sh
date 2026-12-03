#!/bin/sh
# Downloads pinned mongodump/mongorestore and restic into backup/bin/<arch>/ for backup/Dockerfile.
# The binaries are not committed; rerun after bumping a version below.
set -eu

RESTIC_VERSION=0.20.0
RESTIC_SHA256_amd64=0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7
RESTIC_SHA256_arm64=1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef

# Debian has no arm64 build; the Ubuntu 24.04 build (glibc 2.39) runs on python:3.13-slim.
TOOLS_VERSION=100.20.1
TOOLS_ARCH_amd64=x86_64
TOOLS_ARCH_arm64=arm64
TOOLS_SHA256_amd64=20f43dcaa37f5a4841ac5a91da685a488a5ebbd81113c018e25a6b544cc350ea
TOOLS_SHA256_arm64=7644e12e351bceea542921e60769e3ed658fc770dc09eed07bc5cc2a1ca2ca41

ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

check() {
    actual=$(shasum -a 256 "$1" 2>/dev/null || sha256sum "$1")
    actual=${actual%% *}
    if [ "$actual" != "$2" ]; then
        echo "sha256 不匹配：$1（期望 $2，实际 $actual）" >&2
        exit 1
    fi
}

for arch in ${ARCHES:-amd64 arm64}; do
    out="$ROOT/backup/bin/$arch"
    mkdir -p "$out"

    eval restic_sha=\$RESTIC_SHA256_$arch
    curl -fsSL -o "$WORK/restic.bz2" \
        "https://github.com/restic/restic/releases/download/v$RESTIC_VERSION/restic_${RESTIC_VERSION}_linux_$arch.bz2"
    check "$WORK/restic.bz2" "$restic_sha"
    bunzip2 -c "$WORK/restic.bz2" > "$out/restic"

    eval tools_arch=\$TOOLS_ARCH_$arch
    eval tools_sha=\$TOOLS_SHA256_$arch
    name="mongodb-database-tools-ubuntu2404-$tools_arch-$TOOLS_VERSION"
    curl -fsSL -o "$WORK/tools.tgz" "https://fastdl.mongodb.org/tools/db/$name.tgz"
    check "$WORK/tools.tgz" "$tools_sha"
    tar -xzf "$WORK/tools.tgz" -C "$WORK"
    cp "$WORK/$name/bin/mongodump" "$WORK/$name/bin/mongorestore" "$out/"

    chmod 0755 "$out/restic" "$out/mongodump" "$out/mongorestore"
    echo "$arch: restic $RESTIC_VERSION, database tools $TOOLS_VERSION -> $out"
done
