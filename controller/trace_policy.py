"""Check independent request-level frames and byte-accurate SST feedback."""
from collections import Counter

MODE = "heat-only"


def check(events):
    initialized = decoded = files = total_bytes = 0
    accepted = Counter()
    frames = set()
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
            if accepted.pop(row["file"], None) != row["received"]:
                raise ValueError(f"Close feedback mismatch for file {row['file']}")
            files += 1
            total_bytes += row["received"]
        if event == "fragment" and row["role"] == "sst":
            level = row["level"]
            expected = ("hot", "lz4") if level < 2 else (("warm", "zstd") if level == 2 else ("cold", "zstd"))
            if (row["heat"], row["codec"]) != expected:
                raise ValueError(f"Wrong SST codec or heat at level {level}")
            accepted[row["file"]] += row["input_bytes"]
            if row["stream"] in frames or row["index"] != 0:
                raise ValueError("An encoder was reused between independent SST request fragments")
            frames.add(row["stream"])
        if event == "host_grant" or (event == "fragment" and row["role"] == "trailer"):
            raise ValueError("Unexpected SST-level frame or host grant in Heat-Aware Only")
    if initialized != 1 or not frames or not decoded or accepted or not files:
        raise ValueError("Incomplete Heat-Aware Only storage evidence")
    return {"files": files, "independent_frames": len(frames),
            "accepted_sst_bytes": total_bytes, "decoded_fragments": decoded}
