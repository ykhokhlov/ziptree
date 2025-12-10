#!/usr/bin/env python3
"""
zip_tree_s3.py

Test helper: build a tree / structure of a ZIP stored in S3
without opening or extracting any files.

Uses the same logic as unzipper_cloud:
  - find EOCD at the end
  - fetch Central Directory
  - parse CD headers
but stops there and only prints metadata.

No logs_path, no extraction.
"""

import os
import sys
import struct
from typing import Dict, Tuple, Any

from s3_processing.s3_functions import get_s3, s3_exists

# ---- ZIP signatures & sizes (classic ZIP, not ZIP64) -------------------------

EOCD_SIG = b"\x50\x4b\x05\x06"  # End Of Central Directory       ("PK\x05\x06")
CDH_SIG  = b"\x50\x4b\x01\x02"  # Central Directory File Header  ("PK\x01\x02")

EOCD_LEN_FIXED = 22   # EOCD fixed part length (excludes variable comment)
CDH_LEN_FIXED  = 46   # Central Dir Header fixed length

TAIL_READ_LEN  = 128 * 1024  # how many bytes from tail to scan for EOCD

EOCD_STRUCT = struct.Struct("<4s4H2LH")
CDH_STRUCT  = struct.Struct("<4s2H2H2H3I3H2H2I")


# ---- S3 helpers --------------------------------------------------------------

def ranged_get(s3, bucket: str, key: str, start: int, end: int) -> bytes:
    """Inclusive byte-range read from S3: returns object bytes[start:end]."""
    resp = s3.get_object(Bucket=bucket, Key=key, Range=f"bytes={start}-{end}")
    return resp["Body"].read()


def object_size(s3, bucket: str, key: str) -> int:
    """Return the S3 object's content length (bytes)."""
    head = s3.head_object(Bucket=bucket, Key=key)
    return head["ContentLength"]


# ---- ZIP parsing (EOCD → CD) -----------------------------------------------

def find_eocd(s3, bucket: str, key: str) -> Tuple[int, int]:
    """
    Locate EOCD at end of file and return (central_dir_offset, central_dir_size).
    """
    size = object_size(s3, bucket, key)
    tail_span = min(TAIL_READ_LEN, size)
    tail = ranged_get(s3, bucket, key, size - tail_span, size - 1)

    idx = tail.rfind(EOCD_SIG)
    if idx < 0:
        raise RuntimeError("EOCD not found (ZIP may be corrupt or ZIP64 not supported)")

    # Parse the fixed EOCD fields (22 bytes total)
    eocd = tail[idx: idx + EOCD_LEN_FIXED]
    (
        _sig,
        _disk,
        _cd_start_disk,
        _ents_disk,
        _ents_total,
        cd_size,
        cd_offset,
        _comment_len,
    ) = EOCD_STRUCT.unpack(eocd)

    return cd_offset, cd_size


def fetch_central_directory(s3, bucket: str, key: str, cd_offset: int, cd_size: int) -> bytes:
    """Fetch the Central Directory slice via a single range GET."""
    return ranged_get(s3, bucket, key, cd_offset, cd_offset + cd_size - 1)


def parse_central_directory(cd_bytes: bytes) -> Dict[str, Tuple[int, int, int, int]]:
    """
    Scan the Central Directory and build an index:
        { name: (lfh_offset, comp_size, method, flags) }
    We don't use lfh_offset further here, but keep it for completeness.
    """
    out: Dict[str, Tuple[int, int, int, int]] = {}
    mv = memoryview(cd_bytes)
    i = 0

    while i + CDH_LEN_FIXED <= len(cd_bytes):
        if mv[i : i + 4].tobytes() != CDH_SIG:
            break  # end of CD reached or corrupt

        (
            _sig,
            _ver_made,
            _ver_need,
            flags,
            method,
            _t,
            _d,
            _crc,
            comp_size,
            _uncomp,
            name_len,
            extra_len,
            comment_len,
            _disk_start,
            _int_attr,
            _ext_attr,
            lfh_offset,
        ) = CDH_STRUCT.unpack_from(cd_bytes, i)

        i += CDH_LEN_FIXED

        name = mv[i : i + name_len].tobytes().decode("utf-8", errors="replace")
        i += name_len + extra_len + comment_len

        out[name] = (lfh_offset, comp_size, method, flags)

    return out


# ---- Tree building -----------------------------------------------------------

def build_tree(names) -> Dict[str, Any]:
    """
    Build a nested dict representing a directory tree from a list of paths.
    Example:
      "a/b/c.txt" →
        {"a": {"b": {"c.txt": {}}}}
    """
    root: Dict[str, Any] = {}
    for full in names:
        # keep trailing '/' directories as nodes, but strip for split
        path = full.rstrip("/")
        parts = path.split("/") if path else ["/"]
        node = root
        for part in parts:
            node = node.setdefault(part, {})
    return root


def print_tree(tree: Dict[str, Any], prefix: str = "") -> None:
    """Pretty-print the directory tree."""
    # sort entries for stable output
    items = sorted(tree.items())
    for i, (name, subtree) in enumerate(items):
        connector = "└── " if i == len(items) - 1 else "├── "
        print(prefix + connector + name)
        if subtree:
            next_prefix = prefix + ("    " if i == len(items) - 1 else "│   ")
            print_tree(subtree, next_prefix)


# ---- High-level API ----------------------------------------------------------

def describe_zip_s3(bucket: str, key: str) -> Dict[str, Any]:
    """
    Connects to S3, reads EOCD + Central Directory,
    and returns a structure describing the ZIP entries.
    """
    s3, _ = get_s3(bucket)
    if not s3_exists(s3, bucket, key):
        raise FileNotFoundError(f"s3://{bucket}/{key} not found")

    cd_offset, cd_size = find_eocd(s3, bucket, key)
    cd_bytes = fetch_central_directory(s3, bucket, key, cd_offset, cd_size)
    index = parse_central_directory(cd_bytes)

    # Build tree from names
    names = list(index.keys())
    tree = build_tree(names)

    # Build a flat list of entries with some metadata
    entries = []
    for name, (lfh_offset, comp_size, method, flags) in sorted(index.items()):
        entries.append(
            {
                "name": name,
                "lfh_offset": lfh_offset,
                "compressed_size": comp_size,
                "method": method,
                "flags": flags,
            }
        )

    return {
        "bucket": bucket,
        "key": key,
        "cd_offset": cd_offset,
        "cd_size": cd_size,
        "entries": entries,
        "tree": tree,
    }


# ---- CLI ---------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    import re
    import json

    DEFAULT_BUCKET = os.getenv("ZIP_SOURCE_BUCKET", "telemetry-storage")
    DEFAULT_KEY = os.getenv(
        "ZIP_SOURCE_KEY",
        "S264452X1C35671/logs_ds-ootbi-01_19_08_2025_13_04_25.zip",
    )

    parser = argparse.ArgumentParser(
        description="Print ZIP structure (Central Directory) from an S3-stored ZIP."
    )
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--key", default=DEFAULT_KEY)
    parser.add_argument("s3uri", nargs="?", help="optional S3 URI like s3://bucket/key")
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="print only JSON with entries, no tree view",
    )

    args = parser.parse_args()

    # Optional single-arg s3://bucket/key override
    if args.s3uri:
        m = re.match(r"^s3://([^/]+)/(.+)$", args.s3uri)
        if not m:
            parser.error("Invalid s3 URI. Expected s3://bucket/key")
        args.bucket, args.key = m.group(1), m.group(2)

    info = describe_zip_s3(args.bucket, args.key)

    if not args.json_only:
        print(f"ZIP structure for s3://{info['bucket']}/{info['key']}")
        print(f"Central Directory offset: {info['cd_offset']}, size: {info['cd_size']}")
        print("\nTree:")
        print_tree(info["tree"])
        print("\nEntries:")

    print(json.dumps(info["entries"], indent=2))
