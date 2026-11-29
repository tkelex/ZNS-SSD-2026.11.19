"""Run randomized matched blocks of four schemes, one fresh FEMU instance at a time."""
import argparse
import hashlib
import json
import random
import subprocess
import sys
from pathlib import Path

from collect import CASES, SCHEMES, device, parse_db, parse_ycsb


def digest(path):
    with Path(path).open("rb") as f:
        h=hashlib.sha256()
        for data in iter(lambda:f.read(1<<20),b""):
            h.update(data)
    return h.hexdigest()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("machines",type=Path,help="directory with one <scheme>.json per scheme")
    p.add_argument("output",type=Path)
    p.add_argument("--records",type=int,default=65536)
    p.add_argument("--operations",type=int,default=32768)
    p.add_argument("--repeats",type=int,default=3)
    p.add_argument("--seed",type=int,default=73)
    p.add_argument("--order-seed",type=int,default=20261129)
    p.add_argument("--timeout",type=int,default=900)
    p.add_argument("--cases",nargs="+",choices=CASES,default=list(CASES))
    p.add_argument("--schemes",nargs="+",choices=SCHEMES,default=list(SCHEMES))
    a=p.parse_args()
    if min(a.records,a.operations,a.repeats)<1:
        p.error("Counts must be positive")
    runs=[]
    rng=random.Random(a.order_seed)
    configs={}
    for s in a.schemes:
        path=(a.machines/(s+".json")).resolve(strict=True)
        m=json.loads(path.read_text())
        if m["scheme"]!=s:
            raise ValueError(f"Wrong scheme in {path}")
        bundle=Path(m["bundle"])
        build=json.loads((bundle/"build.json").read_text())
        if build["rootfs_sha256"]!=digest(bundle/"rootfs.ext4") or build["kernel_sha256"]!=digest(bundle/"vmlinuz"):
            raise ValueError(f"Changed guest build: {s}")
        configs[s]=dict(machine=m,package=build,qemu_sha256=digest(m["qemu"]))
    for trial in range(1,a.repeats+1):
        cases=list(a.cases)
        rng.shuffle(cases)
        for case in cases:
            schemes=list(a.schemes)
            rng.shuffle(schemes)
            for s in schemes:
                runs.append(dict(trial=trial,scheme=s,case=case,seed=a.seed+trial-1))
    out=a.output.resolve()
    out.mkdir(parents=True,exist_ok=True)
    runner=Path(__file__).with_name("run_vm.py")
    plan=dict(configs=configs,records=a.records,operations=a.operations,order_seed=a.order_seed,runs=runs,
              launcher_sha256=digest(runner),collector_sha256=digest(Path(__file__).with_name("collect.py")))
    plan_path=out/"suite.json"
    if plan_path.exists():
        original=json.loads(plan_path.read_text())
        # An improved log parser can validate existing measurements. All
        # settings that affect the running VM must still match exactly.
        if dict(original,collector_sha256=plan["collector_sha256"])!=plan:
            raise ValueError("The measured workload or build changed; select a new result directory")
    else:
        plan_path.write_text(json.dumps(plan,indent=2)+"\n")
    for i,r in enumerate(runs,1):
        s,case,trial,seed=r["scheme"],r["case"],r["trial"],r["seed"]
        dst=out/"runs"/("r%02d"%trial)/case/s
        marker=dst/"validated"
        parser_revision=plan["collector_sha256"]
        if marker.is_file() and marker.read_text().strip()==parser_revision:
            continue
        if dst.exists():
            status=dst/"guest/exit-code"
            if not status.is_file() or status.read_text().strip()!="0":
                raise RuntimeError(f"An incomplete VM attempt exists: {dst}")
            saved=json.loads((dst/"provenance.json").read_text())
            job=dict(scheme=s,case=case,trial=trial,seed=seed,records=a.records,operations=a.operations,
                     guest_options=configs[s]["machine"].get("guest_options",{}))
            if (saved["job"]!=job or saved["qemu_sha256"]!=configs[s]["qemu_sha256"]
                or saved["machine"]!=configs[s]["machine"] or saved["bundle"]!=configs[s]["package"]):
                raise RuntimeError(f"Different build or job recorded in {dst}")
        else:
            print(f"[{i}/{len(runs)}] r{trial} {case} {s}",flush=True)
            argv=[sys.executable,str(runner),str(a.machines/(s+".json")),case,str(dst),
                  "--records",str(a.records),"--operations",str(a.operations),"--trial",str(trial),
                  "--seed",str(seed),"--timeout",str(a.timeout)]
            subprocess.run(argv,check=True)
        logs=dst/"guest/logs"
        if case.startswith("db-"):
            seq=case[3:].split("-")
            for op,phase in zip(seq,("prepare","measure") if len(seq)==2 else ("measure",)):
                result,_=parse_db((logs/(phase+".log")).read_text(errors="replace"),op)
                expected=a.records if op in ("fillseq","fillrandom") else a.operations
                if result["operations"]!=expected:
                    raise ValueError(f"Unexpected {op} operation count: {result['operations']} vs {expected}")
        else:
            for phase,expected in (("load",a.records),("run",a.operations)):
                parse_ycsb((logs/(phase+".log")).read_text(errors="replace"),phase,expected,seed,case)
        device(dst/"device.jsonl",s)
        marker.write_text(parser_revision+"\n")
    print(f"Completed {len(runs)} jobs",flush=True)


if __name__=="__main__":
    main()
