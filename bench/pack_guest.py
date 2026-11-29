"""Package prebuilt RocksDB/ZenFS/YCSB tools from a Linux guest into a bootable, read-only root."""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path


def sha(path):
    with path.open("rb") as f:
        h = hashlib.sha256()
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def copy_dependencies(binary, root):
    result = subprocess.run(["ldd", binary], capture_output=True, text=True)
    if "not found" in result.stdout:
        raise ValueError(result.stdout)
    for line in result.stdout.splitlines():
        match = re.search(r"(?:=>\s+|^\s*)(/\S+)\s+\(", line)
        if match:
            src = Path(match[1])
            dest = root / str(src).lstrip("/")
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--bin-dir", type=Path, required=True, help="db_bench, zenfs, ycsb, and optional verify executable")
    p.add_argument("--workloads", type=Path, required=True, help="YCSB-cpp workloads directory")
    p.add_argument("--kernel", type=Path)
    p.add_argument("--db-only", action="store_true", help="early db_bench smoke test before the YCSB build finishes")
    a = p.parse_args()
    out = a.output.resolve()
    out.mkdir(exist_ok=False)
    boot = a.kernel or Path("/boot") / ("vmlinuz-" + platform.release())
    shutil.copy2(boot, out/"vmlinuz")
    binaries = {"db_bench": a.bin_dir/"db_bench", "zenfs": a.bin_dir/"zenfs"}
    if not a.db_only:
        binaries["ycsb"] = a.bin_dir/"ycsb"
    for optional in ("verify", "verify_sst", "device_stats"):
        if (a.bin_dir/optional).is_file():
            binaries[optional] = a.bin_dir/optional
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        root = Path(tmp)
        for sub in ("bin", "dev", "etc", "lib", "opt/lab", "proc", "results", "sys", "tmp", "run", "drivers"):
            (root/sub).mkdir(parents=True, exist_ok=True)
        core = {"bin/busybox": Path(shutil.which("busybox")), "usr/bin/python3": Path(sys.executable).resolve(),
                "opt/lab/blkzone": Path(shutil.which("blkzone")), "opt/lab/nvme": Path(shutil.which("nvme"))}
        for label, src in binaries.items():
            core["opt/lab/"+label] = src
        for rel, src in core.items():
            dest = root/rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            subprocess.run(["strip", "--strip-debug", dest], check=True)
            copy_dependencies(src, root)
        for name in ("sh", "mount", "umount", "sync", "mkdir", "cat", "ls", "sleep", "poweroff", "insmod", "cp", "date"):
            (root/"bin"/name).symlink_to("busybox")
        stdlib = Path(sysconfig.get_path("stdlib"))
        dst = root/str(stdlib).lstrip("/")
        shutil.copytree(stdlib, dst, ignore=shutil.ignore_patterns("__pycache__", "test", "tests", "site-packages",
                        "dist-packages", "ensurepip", "idlelib", "tkinter"))
        for mod in (dst/"lib-dynload").glob("*.so"):
            copy_dependencies(mod, root)
        module_names = []
        for module in ("virtio_blk", "ext4", "mq-deadline", "nvme"):
            deps = subprocess.check_output(["modprobe", "--show-depends", module], text=True)
            for row in deps.splitlines():
                words = row.split()
                if words and words[0] == "insmod":
                    src = Path(words[1])
                    if src.suffix != ".ko":
                        raise ValueError(f"Expected uncompressed module from this lab kernel: {src}")
                    if src.name not in module_names:
                        shutil.copy2(src, root/"drivers"/src.name)
                        module_names.append(src.name)
        script_dir = Path(__file__).resolve().parent
        shutil.copy2(script_dir/"guest.py", root/"opt/lab/guest.py")
        for w in "abcf":
            shutil.copy2(a.workloads/("workload"+w), root/"opt/lab"/("workload"+w))
        init = root/"lab-init"
        init.write_text("""#!/bin/sh
export HOME=/tmp PATH=/opt/lab:/usr/bin:/bin TZ=UTC LC_ALL=C
export LD_LIBRARY_PATH=/usr/local/lib:/lib/x86_64-linux-gnu:/usr/lib/x86_64-linux-gnu:/lib
mount -t devtmpfs devtmpfs /dev || true
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t tmpfs -o mode=1777 tmpfs /tmp
mount -t tmpfs tmpfs /run
mount -t ext4 /dev/vdb /results || { echo 'result carrier mount failed'; poweroff -f; }
""" + "".join(f"insmod /drivers/{m} || {{ echo 'module load failed: {m}' > /results/error; sync; poweroff -f; }}\n"
              for m in module_names) + """
/usr/bin/python3 -B /opt/lab/guest.py >/results/guest.log 2>&1
echo $? > /results/exit-code
sync
umount /results
poweroff -f
""", encoding="utf-8")
        init.chmod(0o755)
        disk = out/"rootfs.ext4"
        used = sum(f.stat().st_size for f in root.rglob("*") if f.is_file() and not f.is_symlink())
        with disk.open("xb") as handle:
            handle.truncate(max(192 << 20, used*2))
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-O","^orphan_file,^metadata_csum_seed",
                        "-d",str(root),str(disk)], check=True)
        metadata = {"kernel_release":platform.release(), "kernel_sha256":sha(boot),
                    "source_binaries":{k:sha(v) for k,v in binaries.items()},
                    "packaged_binaries":{k:sha(root/"opt/lab"/k) for k in binaries},
                    "guest_runner_sha256":sha(root/"opt/lab/guest.py"),
                    "workloads_sha256":{w:sha(root/"opt/lab"/("workload"+w)) for w in "abcf"},
                    "rootfs_sha256":sha(disk)}
        (out/"build.json").write_text(json.dumps(metadata,indent=2)+"\n")
    print(out)


if __name__ == "__main__":
    main()
