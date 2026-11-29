"""Boot a private kernel, read-only guest image, results disk and fresh memory-backed FEMU."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


SCHEMES=("baseline","cczns","heat-aware-only","co-design")


def checked_file(path):
    f=Path(path).resolve(strict=True)
    if not f.is_file():
        raise ValueError(f"Expected a regular file: {f}")
    return f


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("machine",type=Path,help="JSON with qemu, bios, bundle, device and optional guest_options")
    p.add_argument("case",help="verify, db-fillseq, db-fillrandom-overwrite, ycsb-a, etc.")
    p.add_argument("output",type=Path)
    p.add_argument("--records",type=int,default=65536)
    p.add_argument("--operations",type=int,default=32768)
    p.add_argument("--seed",type=int,default=73)
    p.add_argument("--trial",type=int,default=1)
    p.add_argument("--timeout",type=int,default=600)
    a=p.parse_args()
    m=json.loads(a.machine.read_text())
    if m["scheme"] not in SCHEMES or min(a.records,a.operations,a.timeout)<1:
        p.error("Unrecognized scheme or invalid run settings")
    qemu=checked_file(m["qemu"])
    bundle=Path(m["bundle"]).resolve(strict=True)
    kernel,img=checked_file(bundle/"vmlinuz"),checked_file(bundle/"rootfs.ext4")
    bios=Path(m["bios"]).resolve(strict=True)
    if not m["device"].startswith("femu,") or any(c in m["device"] for c in "\r\n"):
        raise ValueError("Expected a private memory-backed FEMU device")
    out=a.output.resolve()
    out.mkdir(parents=True,exist_ok=False)
    build=json.loads((bundle/"build.json").read_text())
    job=dict(scheme=m["scheme"],case=a.case,records=a.records,operations=a.operations,seed=a.seed,trial=a.trial,
             guest_options=m.get("guest_options",{}))
    env=dict(os.environ, SSTLAB_PAGEABLE="1")
    env.update({k:str(v).replace("{output}",str(out)) for k,v in m.get("controller_env",{}).items()
                if k.startswith("SSTLAB_")})
    # Each controller uses its own trace on tmpfs while the workload runs.
    # Copy it to the results volume only after the VM has stopped.
    ram=Path("/dev/shm")
    with tempfile.TemporaryDirectory(dir=out) as temp, tempfile.TemporaryDirectory(dir=ram) as trace_dir:
        live_trace=Path(trace_dir)/"device.jsonl"
        env["SSTLAB_TRACE"]=str(live_trace)
        scratch=Path(temp)
        carrier=scratch/"out.ext4"
        init=scratch/"initial"
        init.mkdir()
        (init/"job.json").write_text(json.dumps(job,indent=2)+"\n")
        with carrier.open("xb") as f:
            f.truncate(96<<20)
        subprocess.run(["mke2fs","-q","-F","-t","ext4","-O","^orphan_file,^metadata_csum_seed",
                        "-d",str(init),str(carrier)],check=True)
        argv=[str(qemu),"-nodefaults","-no-reboot","-display","none","-monitor","none","-nic","none",
              "-L",str(bios),"-machine","pc,accel=kvm","-cpu","host","-smp","4","-m","3072",
              "-kernel",str(kernel),"-append","console=ttyS0 root=/dev/vda ro rootwait init=/lab-init panic=-1 sstlab.disposable=1",
              "-serial","stdio","-drive",f"file={img},if=virtio,format=raw,readonly=on",
              "-drive",f"file={carrier},if=virtio,format=raw","-device",m["device"]]
        with qemu.open("rb") as f:
            digest=hashlib.file_digest(f,"sha256").hexdigest()
        metadata={"job":job,"machine":m,"argv":argv,"bundle":build,"qemu_sha256":digest,
                  "trace_environment":{k:v for k,v in env.items() if k.startswith("SSTLAB_")}}
        (out/"provenance.json").write_text(json.dumps(metadata,indent=2)+"\n")
        try:
            with (out/"console.log").open("wb") as log:
                subprocess.run(argv,stdout=log,stderr=subprocess.STDOUT,check=True,env=env,timeout=a.timeout)
        finally:
            if live_trace.is_file():
                shutil.copyfile(live_trace,out/"device.jsonl")
            export=out/"guest"
            export.mkdir()
            # debugfs interprets quotes in its command string. Use a fixed
            # relative output path so even paths containing spaces work.
            extraction=subprocess.run(["debugfs","-R","rdump / .",str(carrier)],cwd=export,
                                      capture_output=True,text=True,check=True)
            # Unprivileged debugfs can recover contents but cannot set uid 0.
            warnings=[line for line in extraction.stderr.splitlines() if
                      "Operation not permitted while changing ownership" not in line and
                      not line.startswith("debugfs ")]
            if warnings:
                (out/"extraction.log").write_text("\n".join(warnings)+"\n")
            empty=export/"lost+found"
            if empty.is_dir() and not any(empty.iterdir()):
                empty.rmdir()
        result=out/"guest/exit-code"
        if not result.exists() or result.read_text().strip()!="0":
            raise RuntimeError(f"Guest job failed: inspect {out}/guest/guest.log and console.log")
        checks=json.loads((export/"guest-sha256.json").read_text())
        for name,expected in checks.items():
            f=(export/name).resolve()
            if not f.is_relative_to(export) or hashlib.sha256(f.read_bytes()).hexdigest()!=expected:
                raise ValueError("Result checksum mismatch: "+name)
    print(f"Completed {m['scheme']} {a.case} trial {a.trial}")


if __name__=="__main__":
    main()
