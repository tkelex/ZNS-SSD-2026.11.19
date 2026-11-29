"""Run a single real ZenFS database on a freshly booted, private FEMU namespace."""
import fcntl
import hashlib
import json
import os
import platform
import re
import struct
import subprocess
import time
from pathlib import Path


OUT = Path("/results")
BIN = Path("/opt/lab")
DEV = Path("/dev/nvme0n1")
SYS = Path("/sys/block/nvme0n1")
URI = "zenfs://dev:nvme0n1"


def save(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")


def zone_report():
    count = int((SYS/"queue/nr_zones").read_text())
    buf = bytearray(16 + 64*count)
    struct.pack_into("=QII",buf,0,0,count,0)
    with DEV.open("rb", buffering=0) as f:
        fcntl.ioctl(f.fileno(), 0xc0101282, buf, True)  # BLKREPORTZONE
    nr, flags = struct.unpack_from("=II",buf,8)
    rows = []
    for i in range(nr):
        off = 16+64*i
        start, length, wp, kind, condition = struct.unpack_from("=QQQBB",buf,off)
        capacity = struct.unpack_from("=Q",buf,off+32)[0] if flags & 1 else length
        rows.append(dict(start_sector=start, len_sectors=length, capacity_sectors=capacity,
                         write_pointer=wp, zone_type=kind, condition=condition))
    return rows


def main():
    if "sstlab.disposable=1" not in Path("/proc/cmdline").read_text().split():
        raise RuntimeError("Expected a private VM booted by run_vm.py")
    j = json.loads((OUT/"job.json").read_text())
    scheme, case = j["scheme"], j["case"]
    opts = j.get("guest_options", {})
    for _ in range(120):
        if DEV.is_block_device():
            break
        time.sleep(.1)
    model = next(f.read_text().strip() for f in (SYS/"device/model",SYS/"device/device/model") if f.exists())
    if (SYS/"queue/zoned").read_text().strip() != "host-managed" or not re.search(r"FEMU|CCZNS|ZNS", model, re.I):
        raise RuntimeError(f"Unexpected device: {model}")
    zones = zone_report()
    if len(zones)<32 or any(z["condition"] != 1 or z["start_sector"]!=z["write_pointer"] for z in zones):
        raise RuntimeError("Expected at least 32 freshly created empty zones")
    sched = SYS/"queue/scheduler"
    sched.write_text("mq-deadline")
    if "[mq-deadline]" not in sched.read_text():
        raise RuntimeError("mq-deadline selection failed")
    logs = OUT/"logs"
    logs.mkdir()
    events = []
    def run(name, args, *, soft=False):
        argv=list(map(str,args))
        event=dict(name=name,argv=argv,start_ns=time.monotonic_ns(),start_unix_ns=time.time_ns())
        events.append(event)
        save(OUT/"commands.json",events)
        with (logs/(name+".log")).open("wb") as log:
            code=subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT).returncode
        event.update(exit_code=code,end_ns=time.monotonic_ns(),end_unix_ns=time.time_ns())
        save(OUT/"commands.json",events)
        if code and not soft:
            raise RuntimeError(f"{name} exited with {code}; see logs/{name}.log")
    run("identify", [BIN/"nvme","id-ns",DEV,"-o","json"])
    # A controller may require an explicit LBA format, e.g. separate metadata.
    # This is an existing, empty RAM namespace of this VM, verified above.
    if opts.get("format_args"):
        run("namespace-format", [BIN/"nvme","format",DEV,*opts["format_args"]])
        run("identify-formatted", [BIN/"nvme","id-ns",DEV,"-o","json"])
        zones=zone_report()
        if not zones or any(z["condition"] != 1 for z in zones):
            raise RuntimeError("Unexpected zone state after namespace format")
    aux = Path("/tmp/zenfs-aux")
    aux.mkdir()
    run("mkfs",[BIN/"zenfs","mkfs","--zbd=nvme0n1","--aux_path="+str(aux),*opts.get("mkfs_args",[])])
    save(OUT/"geometry.json",dict(model=model,kernel=platform.release(),scheduler=sched.read_text().strip(),
         zone_count=len(zones),first_zone=zones[0],sector_bytes=int((SYS/"queue/logical_block_size").read_text()),
         online_vcpus=os.cpu_count(),meminfo=Path("/proc/meminfo").read_text().splitlines()[0]))
    seed=int(j["seed"])
    os.environ["SSTLAB_SEED"]=str(seed)
    compression="snappy" if scheme=="baseline" else "none"
    if opts.get("env"):
        os.environ.update(opts["env"])
    common=["--fs_uri="+URI,"--db=/sstlab","--compression_type="+compression,
        "--num="+str(j["records"]),"--value_size=1024","--key_size=16","--seed="+str(seed),
        "--threads=1","--histogram=1","--statistics=1","--use_direct_reads=1",
        "--use_direct_io_for_flush_and_compaction=1","--write_buffer_size=2097152",
        "--target_file_size_base=2097152","--max_bytes_for_level_base=4194304",
        "--max_bytes_for_level_multiplier=3","--level_compaction_dynamic_level_bytes=0",
        "--level0_file_num_compaction_trigger=4","--max_background_jobs=2",*opts.get("db_args",[])]
    def snap(label):
        if opts.get("snapshot"):
            run("device-"+label,[v.replace("{label}",label) for v in opts["snapshot"]])
    if case=="verify":
        snap("before-verify")
        verify_codec="snappy" if scheme=="baseline" else "none"
        for action in ("create","read"):
            run("verify-"+action,[BIN/"verify",action,URI,"/verify",str(j["records"]),"1024",verify_codec])
        snap("after-verify")
    elif case.startswith("db-"):
        seq=case[3:].split("-")
        if seq[0] not in ("fillseq","fillrandom") or len(seq)>2 or (len(seq)==2 and seq[1] not in ("overwrite","updaterandom")):
            raise ValueError("Unknown db_bench case: "+case)
        for i,op in enumerate(seq):
            phase="prepare" if len(seq)>1 and not i else "measure"
            args=list(common)
            if i:
                args.extend(["--use_existing_db=1","--reads="+str(j["operations"]),"--writes="+str(j["operations"])])
            snap("before-"+phase)
            run(phase,[BIN/"db_bench",*args,"--benchmarks="+op+",flush,waitforcompaction,stats"])
            snap("after-"+phase)
        # Reads from a reopened database exercise ZenFS and SST checksums.
        run("reopen-read",[BIN/"db_bench",*common,"--use_existing_db=1","--benchmarks=readseq",
                           "--reads="+str(min(j["records"],1024))])
    elif case.startswith("ycsb-"):
        variant=case[5:]
        if variant not in ("a","b","c","f","writeheavy"):
            raise ValueError("Unknown YCSB case: "+case)
        workload = "a" if variant=="writeheavy" else variant
        props={"recordcount":j["records"],"operationcount":j["operations"],"fieldcount":1,"fieldlength":1024,
               "workloadseed":seed,"measurementtype":"hdrhistogram","writeallfields":"true",
               "rocksdb.dbname":"/sstlab","rocksdb.fs_uri":URI,
               "rocksdb.compression":"snappy" if scheme=="baseline" else "no",
               "rocksdb.use_direct_io_for_flush_compaction":"true","rocksdb.use_direct_reads":"true",
               "rocksdb.write_buffer_size":2097152,"rocksdb.target_file_size_base":2097152,
               "rocksdb.max_bytes_for_level_base":4194304,"rocksdb.max_bytes_for_level_multiplier":3,
               "rocksdb.level_compaction_dynamic_level_bytes":"false","rocksdb.level0_file_num_compaction_trigger":4,
               "rocksdb.max_background_jobs":2,"rocksdb.enable_statistics":"true","rocksdb.destroy":"false",
               "rocksdb.dump_stats_on_cleanup":"true"}
        if variant=="writeheavy":
            props.update(readproportion=0,updateproportion=1,readmodifywriteproportion=0,insertproportion=0,scanproportion=0)
        props.update(opts.get("ycsb_props",{}))
        for phase in ("load","run"):
            args = [BIN/"ycsb","-"+phase,"-db","rocksdb","-P",BIN/("workload"+workload),"-threads","1","-s"]
            for k,value in props.items():
                args.extend(["-p",f"{k}={value}"])
            snap("before-"+phase)
            run(phase,args)
            snap("after-"+phase)
    else:
        raise ValueError(case)
    run("zenfs-df",[BIN/"zenfs","df","--zbd=nvme0n1"])
    save(OUT/"zones-after.json",zone_report())
    # Preserve RocksDB INFO logs where ZenFS placed them in its auxiliary FS.
    for idx,log in enumerate(sorted(aux.rglob("LOG"))):
        (logs/f"rocksdb-info-{idx}.log").write_bytes(log.read_bytes())


if __name__=="__main__":
    try:
        main()
    finally:
        if (OUT/"logs").is_dir():
            paths=list((OUT/"logs").glob("*.log"))+[p for p in OUT.glob("*.json") if p.name!="guest-sha256.json"]
            hashes={str(p.relative_to(OUT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
            save(OUT/"guest-sha256.json",hashes)
