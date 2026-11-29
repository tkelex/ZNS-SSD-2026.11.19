"""Check the public CCZNS encoder and copy-read implementation."""
def check(events):
    inputs = encoded = compress = copy_reads = 0
    for row in events:
        if row.get("status", 0):
            raise ValueError(f"CCZNS device reported an I/O error: {row}")
        if row["event"] == "cczns_compress":
            if row["fixed_ratio"] != 0:
                raise ValueError("CCZNS used a prescribed compression ratio")
            inputs += row["valid_bytes"]
            encoded += row["encoded_bytes"]
            compress += 1
        elif row["event"] == "cczns_io":
            copy_reads += bool(row["read_copy"])
        else:
            raise ValueError(f"Unexpected CCZNS event: {row['event']}")
    if not (inputs and encoded and compress and copy_reads):
        raise ValueError("Missing CCZNS compression or compressed-region read evidence")
    return {"input_bytes": inputs, "encoded_bytes": encoded, "compression_commands": compress,
            "copy_read_commands": copy_reads}
