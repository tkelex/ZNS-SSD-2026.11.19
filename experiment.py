"""Build and configure the storage stack selected by the checked-out branch."""
import argparse
import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def configure(profile, args):
    qemu = args.qemu.resolve(strict=True)
    bios = args.bios.resolve(strict=True)
    bundle = args.bundle.resolve(strict=True)
    if not qemu.is_file() or not (bios / "bios.bin").is_file():
        raise ValueError("Supply the FEMU executable and its pc-bios directory")
    for name in ("build.json", "vmlinuz", "rootfs.ext4"):
        if not (bundle / name).is_file():
            raise FileNotFoundError(bundle / name)
    machine = dict(profile, qemu=str(qemu), bios=str(bios), bundle=str(bundle))
    verify = dict(machine)
    if profile["scheme"] in ("heat-aware-only", "co-design"):
        verify["controller_env"] = dict(
            machine["controller_env"], SSTLAB_PHYSICAL_ZONE_BYTES="65536",
            SSTLAB_CAPTURE="{output}/physical.bin"
        )
    args.output.mkdir(parents=True, exist_ok=True)
    for suffix, settings in (("", machine), ("-verify", verify)):
        path = args.output / (profile["scheme"] + suffix + ".json")
        path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        print(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build-device", "build-guest"):
        commands.add_parser(name).add_argument("destination", type=Path)
    config = commands.add_parser("configure")
    for arg in ("qemu", "bios", "bundle", "output"):
        config.add_argument("--" + arg, type=Path, required=True)
    args = parser.parse_args()
    profile = json.loads((ROOT / "scheme.json").read_text(encoding="utf-8"))
    scheme = profile["scheme"]
    if args.command == "configure":
        configure(profile, args)
    elif args.command == "build-device":
        variant = "cczns" if scheme == "cczns" else "femu"
        subprocess.run(["bash", ROOT / "controller/build.sh", variant, args.destination], check=True)
    else:
        subprocess.run(["bash", ROOT / "guest/build-guest.sh", scheme, args.destination], check=True)


if __name__ == "__main__":
    main()
