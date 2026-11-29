"""Check one stream per SST, ordered fragments, host grants and close feedback."""
from collections import Counter, defaultdict

MODE = "codesign"


def check(events):
    initialized = decoded = crossed = total_bytes = 0
    accepted = Counter()
    grants, streams, next_index = {}, {}, Counter()
    trailers = set()
    finished_streams = set()
    zones = defaultdict(set)
    for row in events:
        event = row["event"]
        if event == "error":
            raise ValueError(f"Controller error: {row}")
        if event == "init":
            initialized += 1
            if row["mode"] != MODE or (row["warm_zstd"], row["cold_zstd"]) != (1, 5):
                raise ValueError("Unexpected device mode or Zstd levels")
        if event == "read":
            decoded += row["decoded_fragments"]
        if event == "feedback" and row["closed"]:
            fid = row["file"]
            if fid not in trailers or accepted.pop(fid, None) != row["received"]:
                raise ValueError(f"Frame or close feedback mismatch for file {fid}")
            stream = streams.pop(fid)
            if stream in finished_streams:
                raise ValueError(f"Reused a completed encoder stream: {stream}")
            finished_streams.add(stream)
            trailers.remove(fid)
            del next_index[fid]
            crossed += len(zones.pop(fid)) > 1
            total_bytes += row["received"]
        if event == "fragment" and row["role"] == "sst":
            level = row["level"]
            expected = ("hot", "lz4") if level < 2 else (("warm", "zstd") if level == 2 else ("cold", "zstd"))
            if (row["heat"], row["codec"]) != expected:
                raise ValueError(f"Wrong SST codec or heat at level {level}")
            accepted[row["file"]] += row["input_bytes"]
        if event == "host_grant":
            grants[row["zone"]] = row["heat"]
        if event == "fragment" and row["role"] in ("sst", "trailer"):
            fid, stream = row["file"], row["stream"]
            if fid in trailers or streams.setdefault(fid, stream) != stream or row["index"] != next_index[fid]:
                raise ValueError(f"Discontinuous SST stream for file {fid}")
            next_index[fid] += 1
            for zone, position, size in row["spans"]:
                if grants.get(zone) != row["heat"]:
                    raise ValueError(f"Zone {zone} was not granted to {row['heat']}")
                zones[fid].add(zone)
            if row["role"] == "trailer":
                trailers.add(fid)
    if initialized != 1 or not finished_streams or not decoded or streams or accepted or trailers:
        raise ValueError("Incomplete SST frames or close acknowledgements")
    return {"files": len(finished_streams), "complete_sst_frames": len(finished_streams),
            "physical_zones_granted": len(grants), "cross_zone_files": crossed,
            "accepted_sst_bytes": total_bytes, "decoded_fragments": decoded}
