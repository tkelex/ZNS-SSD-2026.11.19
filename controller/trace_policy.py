"""The traditional host codec must leave the FEMU path in raw ZNS mode."""
from collections import Counter


def check(events):
    counts = Counter()
    for row in events:
        event = row["event"]
        counts[event] += 1
        if event not in ("init", "read", "raw_write", "reset"):
            raise ValueError(f"Unexpected baseline device event: {event}")
        if event == "init" and row["mode"] != "baseline":
            raise ValueError("Different FEMU mode")
        if event == "read" and row["decoded_fragments"]:
            raise ValueError("Unexpected device-side decode")
    if counts["init"] != 1 or not counts["raw_write"] or not counts["read"]:
        raise ValueError("Baseline did not exercise normal ZNS writes and reads")
    return {"raw_write_commands": counts["raw_write"], "read_commands": counts["read"]}
