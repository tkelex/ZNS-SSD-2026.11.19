"""Collect completed, integrity-checked isolated VM jobs into per-phase and per-operation tables."""
import argparse
import collections
import csv
import hashlib
import json
import re
import statistics
from pathlib import Path


SCHEMES=("baseline","cczns","heat-aware-only","co-design")
CASES=("db-fillseq","db-fillrandom","db-fillseq-overwrite","db-fillrandom-overwrite",
       "db-fillseq-updaterandom","db-fillrandom-updaterandom","ycsb-a","ycsb-b","ycsb-c","ycsb-f","ycsb-writeheavy")
NUM=r"[+\-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+\-]?\d+)?"


def json_read(p):
    return json.loads(p.read_text(encoding="utf-8"))


def write_csv(p, rows):
    if not rows:
        return
    fields=list(dict.fromkeys(k for row in rows for k in row))
    with p.open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def stats(text):
    count=[]
    for key in ("rocksdb.bytes.written","rocksdb.flush.write.bytes","rocksdb.compact.write.bytes"):
        m=re.findall(r"(?m)^"+re.escape(key)+r"\s*(?:COUNT\s*:\s*|=)(\d+)\s*$",text)
        if not m:
            raise ValueError("Missing phase ticker "+key)
        count.append(int(m[-1]))
    user, flush, compact=count
    return dict(user_bytes=user,flush_bytes=flush,compaction_bytes=compact,
                rocksdb_waf=(flush+compact)/user if user else None)


def parse_db(text, op):
    line=re.search(r"(?m)^"+re.escape(op)+r"\s*:\s*("+NUM+r") micros/op\s+("+NUM+
                   r") ops/sec\s+("+NUM+r") seconds\s+(\d+) operations;([^\n]*)",text)
    if not line:
        raise ValueError("Missing db_bench result for "+op)
    count=int(line[4])
    rest=text[line.end():]
    hist=re.search(r"(?m)^Count:\s*(\d+) [^\n]*\n.*?^Percentiles:[^\n]*?\bP99:\s*("+NUM+r")",rest,re.S)
    if not hist or int(hist[1])!=count:
        raise ValueError(f"Missing/mismatched operation histogram for {op}; expected {count}")
    rate=re.search(r"("+NUM+r") MB/s",line[5])
    phase=dict(operations=count,ops_s=float(line[2]),duration_s=float(line[3]),
               db_reported_MB_s=float(rate[1]) if rate else None,**stats(text))
    return phase, [dict(operation=op,samples=count,p99_us=float(hist[2]))]


def parse_ycsb(text, phase, expected, seed, case):
    if f"YCSB_WORKLOAD_SEED={seed}" not in text:
        raise ValueError("Missing workload seed")
    def field(name):
        hit=re.search(r"(?im)^"+phase+r" "+re.escape(name)+r":\s*("+NUM+r")\s*$",text)
        if not hit:
            raise ValueError("Missing YCSB "+name)
        return float(hit[1])
    n=int(field("operations(ops)"))
    line=re.search(r"(?im)^"+phase+r" histogram (\d+) operations;([^\n]+)",text)
    if n!=expected or not line:
        raise ValueError("Missing final YCSB transaction count or histogram")
    samples=[dict(operation=op,samples=int(c),p99_us=float(p99))
             for op,c,p99 in re.findall(r"\[([^:\]]+):\s*Count=(\d+)[^\]]*?\s99=("+NUM+r")",line[2]) if int(c)]
    counts={row["operation"]:row["samples"] for row in samples}
    allowed={"ycsb-a":{"READ","UPDATE"},"ycsb-b":{"READ","UPDATE"},"ycsb-c":{"READ"},
             "ycsb-f":{"READ","UPDATE"},"ycsb-writeheavy":{"UPDATE"}}
    if not counts or not set(counts)<=(allowed[case] if phase=="run" else {"INSERT"}):
        raise ValueError(f"Unexpected YCSB operation types or failures: {counts}")
    # YCSB-cpp measures individual DB calls. Workload F makes one read in
    # every transaction, followed by an update for each read-modify-write.
    calls=sum(counts.values())
    if calls!=int(line[1]) or len(counts)!=len(samples):
        raise ValueError(f"Incomplete YCSB call histogram: {line[0]}")
    if phase=="run" and case=="ycsb-f":
        if counts.get("READ",0)!=n or counts.get("UPDATE",0)>n:
            raise ValueError(f"Inconsistent read-modify-write histogram: {counts}")
    elif calls!=n:
        raise ValueError(f"Expected {n} database calls, got {calls}")
    return dict(operations=n,histogram_calls=calls,ops_s=field("throughput(ops/sec)"),duration_s=field("runtime(sec)"),
                db_reported_MB_s=None,**stats(text)),samples


def device(path, scheme):
    totals=collections.Counter()
    partitions=collections.defaultdict(collections.Counter)
    file_zones=collections.defaultdict(set)
    generation=collections.Counter()
    streams=set()
    for line in path.open(encoding="utf-8"):
        r=json.loads(line)
        e=r["event"]
        totals["events"]+=1
        if e=="error" or r.get("status",0)!=0:
            raise ValueError(f"Device reported error in {path}: {r}")
        if e=="cczns_compress":
            if r["fixed_ratio"]!=0:
                raise ValueError("CCZNS fixed-ratio model was enabled")
            totals["input"]+=r["valid_bytes"]
            totals["encoded"]+=r["encoded_bytes"]
            totals["media"]+=r["media_bytes"]
            totals["compress_commands"]+=1
        if e=="fragment" and r["role"] in ("sst","trailer"):
            if sum(s[2] for s in r["spans"])!=r["encoded_bytes"]:
                raise ValueError("Physical fragments do not match encoded byte count")
            fid, level, codec=r["file"], r["level"], r["codec"]
            streams.add(r["stream"])
            # A reopened RocksDB can reuse an old file number. A close
            # terminates that SST's lifetime even if a later SST has the same ID.
            file_zones[(fid,generation[fid])].update(span[0] for span in r["spans"])
            parts=partitions[(level,codec)]
            for col,key in (("input","input_bytes"),("encoded","encoded_bytes")):
                totals[col]+=r[key]
                parts[col]+=r[key]
            parts["fragments"]+=1
        if e=="read":
            totals["decoded"]+=r["decoded_fragments"]
        if e=="cczns_io" and r.get("read_copy"):
            totals["copy_reads"]+=1
        if e=="register":
            totals["hints"]+=1
        if e=="close":
            totals["closes"]+=1
            generation[r["file"]]+=1
    if not totals["events"]:
        raise ValueError("No device evidence")
    if scheme!="baseline" and not totals["input"]:
        raise ValueError("The expected device compression path was never exercised")
    # CCZNS reports compressed media bytes. The new model reports SST bytes
    # packed into extents separately from unrelated WAL/manifest/padding IO.
    row=dict(trace_events=totals["events"],sst_input_bytes=totals["input"] if scheme!="baseline" else None,
             sst_encoded_bytes=totals["encoded"] if scheme!="baseline" else None,
             sst_compression_ratio=totals["input"]/totals["encoded"] if totals["encoded"] else None,
             cczns_media_bytes=totals["media"] if scheme=="cczns" else None,
             cczns_compression_commands=totals["compress_commands"] if scheme=="cczns" else None,
             cczns_copy_read_commands=totals["copy_reads"] if scheme=="cczns" else None,
             streams=len(streams) if file_zones else None,cross_zone_files=sum(len(v)>1 for v in file_zones.values()) if file_zones else None,
             file_close_commands=totals["closes"] if file_zones else None,
             decoded_fragments=totals["decoded"] if file_zones else None)
    levels=[dict(level=level,codec=codec,**part) for (level,codec),part in sorted(partitions.items())]
    return row,levels


def groups(rows, keys, metrics):
    by=collections.defaultdict(list)
    for r in rows:
        by[tuple(r[k] for k in keys)].append(r)
    out=[]
    for values,items in sorted(by.items()):
        summary=dict(zip(keys,values))
        summary["trials"]=len(items)
        for metric in metrics:
            vals=[r[metric] for r in items if r.get(metric) is not None]
            for name,calc in (("median",statistics.median),("min",min),("max",max)):
                summary[name+"_"+metric]=calc(vals) if vals else None
        out.append(summary)
    return out


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("runs",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--require-repeats",type=int,default=0,help="require the complete four-scheme matrix")
    a=p.parse_args()
    phases,latencies,devices,levels=[],[],[],[]
    found=set()
    for manifest in sorted(a.runs.rglob("provenance.json")):
        root=manifest.parent
        meta=json_read(manifest)
        j=meta["job"]
        if j["case"]=="verify":
            continue
        key=(j["scheme"],j["case"],j["trial"])
        if key in found:
            raise ValueError(f"Duplicate measured case {key}")
        found.add(key)
        common=dict(scheme=j["scheme"],workload=j["case"],trial=j["trial"],seed=j["seed"])
        source=root.relative_to(a.runs).as_posix()
        guest=root/"guest"
        if (guest/"exit-code").read_text().strip()!="0":
            raise ValueError("Unsuccessful guest run: "+source)
        for rel,expected in json_read(guest/"guest-sha256.json").items():
            path=(guest/rel).resolve()
            if not path.is_relative_to(guest.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
                raise ValueError("Corrupt result: "+source+"/"+rel)
        db=j["case"].startswith("db-")
        seq=j["case"][3:].split("-")
        names=(["prepare","measure"] if len(seq)==2 else ["measure"]) if db else ["load","run"]
        for i,phase in enumerate(names):
            text=(guest/f"logs/{phase}.log").read_text(errors="replace")
            if db:
                stats_row,ops=parse_db(text,seq[i])
            else:
                stats_row,ops=parse_ycsb(text,phase,j["records"] if phase=="load" else j["operations"],j["seed"],j["case"])
            phases.append(dict(**common,phase=phase,**stats_row,source=f"{source}/guest/logs/{phase}.log"))
            latencies.extend(dict(**common,phase=phase,**op,source=f"{source}/guest/logs/{phase}.log") for op in ops)
        d,lv=device(root/"device.jsonl",j["scheme"])
        devices.append(dict(**common,**d,source=source+"/device.jsonl"))
        levels.extend(dict(**common,**r) for r in lv)
    if not found:
        raise ValueError("No completed measurements")
    if a.require_repeats:
        expected={(s,c,t) for s in SCHEMES for c in CASES for t in range(1,a.require_repeats+1)}
        if found!=expected:
            raise ValueError(f"Unexpected job matrix: missing={sorted(expected-found)}, extra={sorted(found-expected)}")
    a.output.mkdir(parents=True,exist_ok=False)
    for name,rows in (("phases",phases),("latencies",latencies),("device",devices),("levels",levels),
        ("phase-summary",groups(phases,["scheme","workload","phase"],["ops_s","db_reported_MB_s","rocksdb_waf"])),
        ("latency-summary",groups(latencies,["scheme","workload","phase","operation"],["p99_us"])),
        ("device-summary",groups(devices,["scheme","workload"],["sst_compression_ratio","cross_zone_files","decoded_fragments"]))):
        write_csv(a.output/(name+".csv"),rows)
    print(f"{len(found)} jobs, {len(phases)} phases, {len(latencies)} operation histograms")


if __name__=="__main__":
    main()
