"""Verify that a recorded VM exercised the storage path built by this branch."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "controller"))
from trace_policy import check


def verify(directory):
    scheme = json.loads((ROOT / "scheme.json").read_text())["scheme"]
    job = json.loads((directory / "provenance.json").read_text())["job"]
    if job["scheme"] != scheme or (directory / "guest/exit-code").read_text().strip() != "0":
        raise ValueError(f"Expected a successful {scheme} job in {directory}")
    commands = json.loads((directory / "guest/commands.json").read_text())
    host_codec = "snappy" if scheme == "baseline" else "none"
    measured = 0
    for command in commands:
        args = command["argv"]
        program = Path(args[0]).name
        if program not in ("db_bench", "ycsb", "verify"):
            continue
        measured += 1
        if program == "db_bench":
            supplied = "--compression_type=" + host_codec in args
        elif program == "ycsb":
            supplied = "rocksdb.compression=" + ("no" if host_codec == "none" else host_codec) in args
        else:
            supplied = args[-1] == host_codec
        if not supplied or command["exit_code"] != 0:
            raise ValueError(f"Host codec or exit status did not match: {command['name']}")
    if not measured:
        raise ValueError("No database client commands")
    with (directory / "device.jsonl").open() as stream:
        result = check(json.loads(line) for line in stream)
    return {"scheme": scheme, "case": job["case"], "trial": job["trial"], **result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    for run in parser.parse_args().runs:
        print(json.dumps(verify(run), sort_keys=True))
