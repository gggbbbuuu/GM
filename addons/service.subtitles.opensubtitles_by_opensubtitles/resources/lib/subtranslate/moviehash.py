# -*- coding: utf-8 -*-
"""Video fingerprint used by BSPlayer (same algorithm as the historic OpenSubtitles hash).

hash = file size + sum of the first 64 KiB + sum of the last 64 KiB, read as
little-endian unsigned 64-bit integers, modulo 2**64, written as 16 hex digits.
Only 128 KiB are read, so it also works on a streaming URL (two range requests).
"""
import struct

CHUNK = 65536


def compute(size, head, tail):
    """Hash from the file ``size`` and its first / last 64 KiB (bytes)."""
    if size < CHUNK * 2 or len(head) < CHUNK or len(tail) < CHUNK:
        raise ValueError("file too small or incomplete read")
    value = size
    for chunk in (head[:CHUNK], tail[-CHUNK:]):
        for (number,) in struct.iter_unpack("<Q", chunk):
            value = (value + number) & 0xFFFFFFFFFFFFFFFF
    return "%016x" % value


def compute_file(path):
    """Hash of a local file (used by tests and the command line)."""
    import os

    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        head = handle.read(CHUNK)
        handle.seek(max(0, size - CHUNK))
        tail = handle.read(CHUNK)
    return compute(size, head, tail)
