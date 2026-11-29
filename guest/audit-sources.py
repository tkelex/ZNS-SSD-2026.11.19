"""Check patch preimages against immutable upstream files and compare postimages."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = Path(__file__).resolve().parent
COMPONENTS = (
    ("rocksdb", "facebook/rocksdb", "c2467b141e840fdba5b3a1810763043e56449fb9", "rocksdb-sst"),
    ("zenfs", "westerndigitalcorporation/zenfs", "a2c3e4e92c8ee1daac07024ad7fad822beeea523", "zenfs-sst"),
    ("YCSB-cpp", "ls4154/YCSB-cpp", "b8e5cc1446a3df02f09d045b045434bdebf27405", "ycsb-measurement"),
    ("CCZNS", "yingjia-wang/CCZNS", "f94914657b33b0437c81605b3c56ced2c0c70b82", "cczns-read"),
)


def blob_id(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def audit(component):
    name, repository, commit, patch_name = component
    patch = HERE / "patches" / f"{patch_name}.patch"
    files = []
    with tempfile.TemporaryDirectory() as directory:
        tree = Path(directory)
        for change in patch.read_text(encoding="utf-8").split("diff --git ")[1:]:
            _, new_path = change.splitlines()[0].split()
            rel = new_path.removeprefix("b/")
            match = re.search(r"^index ([0-9a-f]+)\.\.([0-9a-f]+)", change, re.MULTILINE)
            original, updated = match.groups()
            if original.strip("0"):
                url = f"https://raw.githubusercontent.com/{repository}/{commit}/{rel}"
                with urllib.request.urlopen(url, timeout=30) as stream:
                    data = stream.read()
                if blob_id(data) != original:
                    raise RuntimeError(f"Wrong upstream preimage: {url}")
                target = tree / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            files.append({"path": rel, "base_git_blob": original, "patched_git_blob": updated})
        command = ["git", "-c", "core.autocrlf=false", "apply", str(patch)]
        subprocess.run([*command[:4], "--check", *command[4:]], cwd=tree, check=True)
        subprocess.run(command, cwd=tree, check=True)
        for f in files:
            data = (tree / f["path"]).read_bytes()
            if data != (HERE / "sources" / name / f["path"]).read_bytes():
                raise RuntimeError(f"Patched file differs from delivered source: {f['path']}")
            if blob_id(data) != f["patched_git_blob"]:
                raise RuntimeError(f"Wrong postimage: {f['path']}")
            f["sha256"] = hashlib.sha256(data).hexdigest()
    return {"component": name, "repository": repository, "commit": commit, "files": files}


if __name__ == "__main__":
    scheme = json.loads((HERE.parent / "scheme.json").read_text(encoding="utf-8"))["scheme"]
    names = {
        "baseline": ("YCSB-cpp",),
        "cczns": ("YCSB-cpp", "CCZNS"),
        "heat-aware-only": ("YCSB-cpp", "rocksdb", "zenfs"),
        "co-design": ("YCSB-cpp", "rocksdb", "zenfs"),
    }[scheme]
    with ThreadPoolExecutor(max_workers=4) as jobs:
        print(json.dumps(list(jobs.map(audit, (c for c in COMPONENTS if c[0] in names))), indent=2))
