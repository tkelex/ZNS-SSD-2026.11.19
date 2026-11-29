#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -euo pipefail
if [[ $# != 2 || ( $1 != femu && $1 != cczns ) ]]; then
    echo "Usage: bash build.sh femu|cczns NEW_DIRECTORY" >&2
    exit 2
fi
variant=$1
out=$2
srcset=$(cd "$(dirname "$0")" && pwd)
source "$srcset/SOURCES.lock"
mkdir "$out"
out=$(cd "$out" && pwd)
mkdir "$out/src" "$out/build"
if [[ $variant == femu ]]; then
    archive=${FEMU_ARCHIVE:-"$out/femu-v8.0.0.tar.gz"}
    if [[ ! -e $archive ]]; then
        curl -fL --retry 3 "$FEMU_RELEASE" -o "$archive"
    fi
    echo "$FEMU_RELEASE_SHA256  $archive" | sha256sum -c -
    tar -xzf "$archive" --strip-components=1 -C "$out/src"
    patchfile=femu-v8.0.0-sst-v2.patch
    patch_sha=$FEMU_PATCH_SHA256
    if ! cc -E -include lz4frame.h -x c /dev/null >/dev/null 2>&1; then
        header="$out/src/hw/femu/zns/lz4frame.h"
        curl -fL --retry 3 "$LZ4_HEADER" -o "$header"
        echo "$LZ4_HEADER_SHA256  $header" | sha256sum -c -
    fi
else
    reference=${CCZNS_GIT:-"$out/upstream"}
    if [[ ! -d $reference ]]; then
        git init "$reference"
        git -C "$reference" fetch --depth=1 "$CCZNS_REPO" "$CCZNS_COMMIT"
    fi
    # Reads the commit, independent of local modifications in reference.
    git -C "$reference" archive "$CCZNS_COMMIT:$CCZNS_SOURCE_SUBTREE" | tar -x -C "$out/src"
    patchfile=cczns-f949146-profile.patch
    patch_sha=$CCZNS_PATCH_SHA256
fi
echo "$patch_sha  $srcset/patches/$patchfile" | sha256sum -c -
patch -d "$out/src" -p1 --forward --fuzz=0 < "$srcset/patches/$patchfile"
cd "$out/build"
../src/configure --target-list=x86_64-softmmu --enable-kvm --disable-werror
ninja -j"${JOBS:-4}" qemu-system-x86_64
sha256sum qemu-system-x86_64
