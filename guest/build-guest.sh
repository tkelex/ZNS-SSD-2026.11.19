#!/usr/bin/env bash
# Build a complete guest suite from pinned public source in a fresh directory.
set -euo pipefail
if [[ $# != 2 ]]; then
  echo "usage: build-guest.sh baseline|cczns|heat-aware-only|co-design NEW_OUTPUT_DIR" >&2
  exit 2
fi
scheme=$1
case "$scheme" in baseline|cczns|heat-aware-only|co-design) ;; *) exit 2 ;; esac
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
if [[ -e "$2" ]]; then echo "Output directory already exists: $2" >&2; exit 2; fi
mkdir -p "$2"
out=$(cd -- "$2" && pwd -P)
mkdir -p "$out/bin" "$out/obj"
jobs=${JOBS:-2}
rocks_version=c2467b141e840fdba5b3a1810763043e56449fb9
zenfs_version=a2c3e4e92c8ee1daac07024ad7fad822beeea523
cczns_version=f94914657b33b0437c81605b3c56ced2c0c70b82
ycsb_version=b8e5cc1446a3df02f09d045b045434bdebf27405
hdr_version=733b470eced028fac82a3cbfd064f2dcf545c6bc

checkout() {
  local url=$1 rev=$2 dir=$3
  git init -q "$dir"
  git -C "$dir" remote add origin "$url"
  git -C "$dir" fetch -q --depth 1 --filter=blob:none origin "$rev"
  git -C "$dir" checkout -q --detach FETCH_HEAD
  [[ $(git -C "$dir" rev-parse HEAD) == "$rev" ]]
}

if [[ $scheme == cczns ]]; then
  cc="$out/CCZNS"
  git init -q "$cc"
  git -C "$cc" remote add origin https://github.com/yingjia-wang/CCZNS.git
  git -C "$cc" sparse-checkout init --cone
  git -C "$cc" sparse-checkout set rocksdb zenfs
  git -C "$cc" fetch -q --depth 1 --filter=blob:none origin "$cczns_version"
  git -C "$cc" checkout -q --detach FETCH_HEAD
  [[ $(git -C "$cc" rev-parse HEAD) == "$cczns_version" ]]
  rocks="$cc/rocksdb"
  zen="$cc/zenfs"
  ln -s ../../zenfs "$rocks/plugin/zenfs"
  git -C "$cc" apply --check "$here/patches/cczns-read.patch"
  git -C "$cc" apply "$here/patches/cczns-read.patch"
  stamp_repo=$cc
  stamp=cczns-${cczns_version:0:10}
else
  rocks="$out/rocksdb"
  checkout https://github.com/facebook/rocksdb.git "$rocks_version" "$rocks"
  zen="$rocks/plugin/zenfs"
  checkout https://github.com/westerndigitalcorporation/zenfs.git "$zenfs_version" "$zen"
  if [[ $scheme == heat-aware-only || $scheme == co-design ]]; then
    git -C "$rocks" apply --check "$here/patches/rocksdb-sst.patch"
    git -C "$rocks" apply "$here/patches/rocksdb-sst.patch"
    git -C "$zen" apply --check "$here/patches/zenfs-sst.patch"
    git -C "$zen" apply "$here/patches/zenfs-sst.patch"
  fi
  stamp_repo=$zen
  stamp=v2.1.5
fi
# The ZenFS release script calls git describe on an annotated tag. A shallow
# SHA checkout does not fetch tags, and upstream v2.1.5 is a lightweight tag.
git -C "$stamp_repo" -c user.name='Guest build' -c user.email='build@localhost' \
  tag -a "$stamp" -m "Pinned source for guest build"

make -C "$rocks" -j"$jobs" DEBUG_LEVEL=0 LIB_MODE=static ROCKSDB_PLUGINS=zenfs \
  DISABLE_WARNING_AS_ERROR=1 EXTRA_CXXFLAGS="-Wno-error=array-bounds" \
  static_lib db_bench
install -m755 "$rocks/db_bench" "$out/bin/"

libs=(-Wl,-u,zenfs_filesystem_reg "$rocks/librocksdb.a" -lpthread -lrt -ldl
      -lsnappy -lgflags -lz -lbz2 -llz4 -lzstd -lnuma -lzbd)
mkdir -p "$out/obj/zen-include/rocksdb/plugin"
ln -s "$zen" "$out/obj/zen-include/rocksdb/plugin/zenfs"
g++ -std=c++17 -O2 -DNDEBUG -DOS_LINUX -DROCKSDB_PLATFORM_POSIX \
  -I"$out/obj/zen-include" -I"$rocks" -I"$rocks/include" \
  "$zen/util/zenfs.cc" "${libs[@]}" -o "$out/bin/zenfs"
g++ -std=c++17 -O2 -DNDEBUG -I"$rocks/include" "$here/verify.cc" \
  "${libs[@]}" -o "$out/bin/verify"

y="$out/YCSB-cpp"
checkout https://github.com/ls4154/YCSB-cpp.git "$ycsb_version" "$y"
git -C "$y" submodule update --init --depth 1 HdrHistogram_c
[[ $(git -C "$y/HdrHistogram_c" rev-parse HEAD) == "$hdr_version" ]]
git -C "$y" apply --check "$here/patches/ycsb-measurement.patch"
git -C "$y" apply "$here/patches/ycsb-measurement.patch"
mkdir -p "$out/obj/hdr"
hdr_objects=()
for f in hdr_encoding hdr_histogram hdr_histogram_log hdr_interval_recorder \
         hdr_thread hdr_time hdr_writer_reader_phaser; do
  obj="$out/obj/hdr/$f.o"
  cc -std=c99 -O3 -DNDEBUG -D_GNU_SOURCE -I"$y/HdrHistogram_c/include" \
    -c "$y/HdrHistogram_c/src/$f.c" -o "$obj"
  hdr_objects+=("$obj")
done
ar rcs "$out/obj/hdr/libhdr_histogram_static.a" "${hdr_objects[@]}"
objects=()
for f in "$y"/core/*.cc "$y"/rocksdb/*.cc; do
  object="$out/obj/$(basename "${f%.cc}").o"
  g++ -std=c++20 -O2 -DNDEBUG -DHDRMEASUREMENT -I"$rocks/include" \
    -I"$y" -I"$y/HdrHistogram_c/include" -c "$f" -o "$object"
  objects+=("$object")
done
g++ "${objects[@]}" "$out/obj/hdr/libhdr_histogram_static.a" "${libs[@]}" -o "$out/bin/ycsb"
strip -s "$out"/bin/{db_bench,zenfs,verify,ycsb}
(cd "$out/bin" && sha256sum db_bench zenfs verify ycsb > SHA256SUMS)
"$out/bin/db_bench" --version
