#!/usr/bin/env python3
"""Validate recorded physical spans and independently decode completed SST frames."""
import argparse
import ctypes as c
import ctypes.util
import json
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path
import zlib


class Buffer(c.Structure):
    _fields_ = [("data", c.c_void_p), ("size", c.c_size_t), ("pos", c.c_size_t)]


def bind(lib, name, out, *args):
    fn = getattr(lib, name)
    fn.restype = out
    fn.argtypes = args
    return fn


class Decoder:
    def __init__(self, codec):
        self.codec = codec
        self.state = c.c_void_p()
        size, ptr = c.c_size_t, c.c_void_p
        if codec == "lz4":
            dll = c.CDLL(ctypes.util.find_library("lz4"))
            create = bind(dll, "LZ4F_createDecompressionContext", size, c.POINTER(ptr), c.c_uint)
            self.is_error = bind(dll, "LZ4F_isError", c.c_uint, size)
            self.free = bind(dll, "LZ4F_freeDecompressionContext", size, ptr)
            self.step = bind(dll, "LZ4F_decompress", size, ptr, ptr, c.POINTER(size),
                             ptr, c.POINTER(size), ptr)
            if self.is_error(create(c.byref(self.state), 100)):
                raise ValueError("cannot allocate LZ4F reader")
        else:
            dll = c.CDLL(ctypes.util.find_library("zstd"))
            self.state = bind(dll, "ZSTD_createDCtx", ptr)()
            self.is_error = bind(dll, "ZSTD_isError", c.c_uint, size)
            self.free = bind(dll, "ZSTD_freeDCtx", size, ptr)
            self.step = bind(dll, "ZSTD_decompressStream", size, ptr, c.POINTER(Buffer),
                             c.POINTER(Buffer))
            if not self.state:
                raise ValueError("cannot allocate ZSTD reader")

    def close(self):
        self.free(self.state)

    def decode(self, encoded, expected):
        src = c.create_string_buffer(encoded)
        dest = c.create_string_buffer(expected + 1)
        in_pos = out_pos = 0
        remaining = 1
        while in_pos < len(encoded):
            old_in, old_out = in_pos, out_pos
            if self.codec == "lz4":
                consume = c.c_size_t(len(encoded) - in_pos)
                produce = c.c_size_t(len(dest) - out_pos)
                remaining = self.step(self.state, c.byref(dest, out_pos), c.byref(produce),
                                      c.byref(src, in_pos), c.byref(consume), None)
                in_pos += consume.value
                out_pos += produce.value
            else:
                take = Buffer(c.addressof(src), len(encoded), in_pos)
                put = Buffer(c.addressof(dest), len(dest), out_pos)
                remaining = self.step(self.state, c.byref(put), c.byref(take))
                in_pos, out_pos = take.pos, put.pos
            if self.is_error(remaining) or (in_pos, out_pos) == (old_in, old_out):
                raise ValueError(f"invalid {self.codec} data")
        if out_pos != expected:
            raise ValueError(f"decoded {out_pos} bytes, expected {expected}")
        return dest.raw[:out_pos], remaining == 0


def analyze(trace_path, capture_path):
    counts = Counter()
    levels = defaultdict(Counter)
    pool = {}
    frames = {}
    stream_zones = defaultdict(set)
    closed = set()
    offset = 0
    mode = None
    with ExitStack() as files:
        trace = files.enter_context(trace_path.open(encoding="utf-8"))
        capture = files.enter_context(capture_path.open("rb")) if capture_path else None
        for line_number, line in enumerate(trace, 1):
            row = json.loads(line)
            event = row["event"]
            counts[event] += 1
            if event == "init":
                mode = row["mode"]
                zone_bytes = row["physical_zone"]
                abi = row.get("abi", 1)
            elif event == "host_grant":
                pool[row["zone"]] = row["heat"]
            elif event == "read" and row["decoded_fragments"]:
                counts["reads_from_encoded_media"] += 1
            elif event == "close":
                closed.add(row["file"])
            elif event == "error":
                raise ValueError(f"controller error on line {line_number}: {row}")
            elif event == "fragment":
                size, valid = row["encoded_bytes"], row["input_bytes"]
                role, codec = row["role"], row["codec"]
                if not mode:
                    raise ValueError("fragment without init record")
                if row["capture_offset"] != offset or sum(x[2] for x in row["spans"]) != size:
                    raise ValueError(f"physical length mismatch on line {line_number}")
                for zone, pos, length in row["spans"]:
                    if pos < 0 or pos + length > zone_bytes or length <= 0:
                        raise ValueError(f"invalid physical location on line {line_number}")
                    if role in ("sst", "trailer"):
                        stream_zones[row["stream"]].add(zone)
                        if mode == "codesign" and abi >= 2 and pool.get(zone) != row["heat"]:
                            raise ValueError(f"zone {zone} not granted for {row['heat']} at {line_number}")
                offset += size
                counts["all_media_bytes"] += size
                if role in ("sst", "trailer"):
                    counts["sst_input"] += valid
                    counts["sst_media_bytes_including_trailers"] += size
                    levels[row["level"]]["input"] += valid
                    levels[row["level"]]["encoded"] += size
                if not capture:
                    continue
                encoded = capture.read(size)
                if len(encoded) != size:
                    raise ValueError(f"short capture on line {line_number}")
                if codec == "raw":
                    plain = encoded
                else:
                    stream = row["stream"]
                    if stream not in frames:
                        frames[stream] = Decoder(codec)
                    decoder = frames[stream]
                    plain, finished = decoder.decode(encoded, valid)
                    expected_end = mode == "heat-only" or role == "trailer"
                    if finished != expected_end:
                        raise ValueError(f"unexpected frame boundary on line {line_number}")
                    if finished:
                        decoder.close()
                        del frames[stream]
                        counts["complete_decoded_frames"] += 1
                if len(plain) != valid or zlib.crc32(plain) != row["crc32"]:
                    raise ValueError(f"source CRC mismatch on line {line_number}")
                counts["verified_fragments"] += 1
        if capture and capture.read(1):
            raise ValueError("bytes remain after the last recorded fragment")
    if frames:
        for decoder in frames.values():
            decoder.close()
        raise ValueError(f"{len(frames)} unfinished frames in capture")
    if capture_path and not counts["complete_decoded_frames"]:
        raise ValueError("capture contains no completed compressed frames")
    counts["streams_crossing_physical_zones"] = sum(len(z) > 1 for z in stream_zones.values())
    return {"mode": mode, "captured_bytes_decoded": bool(capture_path),
            "counts": dict(counts), "levels": dict(levels), "unique_closed_files": len(closed)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--capture", type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.trace, args.capture), indent=2, sort_keys=True))
