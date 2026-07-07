#!/usr/bin/env python3
"""
FILE-MAP:
purpose: >
  Pure-Python Chromium LevelDB reader (SSTable footer/index/data-block parse + snappy
  block decompression) to recover the `customGroups` names (cg-<uuid> -> name) from
  compacted/ghost .ldb blocks of the Claude Desktop Local Storage, since the active
  value was wiped empty. No third-party deps (respects supply-chain policy). One-shot
  analysis script; run against a Local Storage/leveldb dir.
plain: >
  Reads the compressed leveldb blocks of the Claude app to recover the NAMES of the
  Code-tab groups that were wiped from the active value but survive in old blocks.
depends_on: []
used_by:
  - "(one-shot recovery tool, run manually by the account-switch flow)"
touches:
  db_tables: []
  env: []
  config_files:
    - "read-only: ~/.claude/account-switch/ui-state/*/leveldb (and backups)"
  cache_keys: []
effects:
  - read-only; parses leveldb files and prints recovered group names
invariants:
  - never writes; pure analysis
  - snappy/leveldb parsing is best-effort, wrapped in try/except per block
END-FILE-MAP
"""
import glob, os, re, struct, sys, json


def unsnappy(data):
    ln = shift = pos = 0
    while True:
        b = data[pos]; pos += 1
        ln |= (b & 0x7f) << shift
        if not (b & 0x80): break
        shift += 7
    out = bytearray()
    while pos < len(data):
        tag = data[pos]; pos += 1
        t = tag & 3
        if t == 0:
            length = tag >> 2
            if length < 60:
                length += 1
            else:
                nb = length - 59; length = 0
                for i in range(nb): length |= data[pos + i] << (8 * i)
                length += 1; pos += nb
            out += data[pos:pos + length]; pos += length
        else:
            if t == 1:
                length = 4 + ((tag >> 2) & 7)
                offset = (((tag >> 5) & 7) << 8) | data[pos]; pos += 1
            elif t == 2:
                length = 1 + (tag >> 2)
                offset = data[pos] | (data[pos + 1] << 8); pos += 2
            else:
                length = 1 + (tag >> 2)
                offset = data[pos] | (data[pos+1] << 8) | (data[pos+2] << 16) | (data[pos+3] << 24); pos += 4
            start = len(out) - offset
            for i in range(length):
                out.append(out[start + i])
    return bytes(out)


def rvarint(d, p):
    r = s = 0
    while True:
        b = d[p]; p += 1
        r |= (b & 0x7f) << s
        if not (b & 0x80): break
        s += 7
    return r, p


def read_block(raw, off, size):
    block = raw[off:off + size]
    if raw[off + size] == 1:
        block = unsnappy(block)
    return block


def block_entries(block):
    n = struct.unpack('<I', block[-4:])[0]
    rstart = len(block) - 4 - 4 * n
    pos = 0; prev = b''; out = []
    while pos < rstart:
        sh, pos = rvarint(block, pos)
        nsh, pos = rvarint(block, pos)
        vl, pos = rvarint(block, pos)
        key = prev[:sh] + block[pos:pos + nsh]; pos += nsh
        val = block[pos:pos + vl]; pos += vl
        out.append((key, val)); prev = key
    return out


def sstable_raw(raw):
    footer = raw[-48:]; p = 0
    _o, p = rvarint(footer, p); _s, p = rvarint(footer, p)
    io, p = rvarint(footer, p); isz, p = rvarint(footer, p)
    index = read_block(raw, io, isz)
    acc = bytearray()
    for _k, v in block_entries(index):
        q = 0
        off, q = rvarint(v, q); size, q = rvarint(v, q)
        try:
            acc += read_block(raw, off, size)
        except Exception:
            pass
    return bytes(acc)


def decode_dir(d):
    names = {}
    for f in glob.glob(d + "/*.ldb"):
        try:
            raw = open(f, 'rb').read(); blob = sstable_raw(raw)
        except Exception:
            raw = open(f, 'rb').read(); blob = b""
        for src in (raw, blob):
            for cid, nm in re.findall(rb'"id":"(cg-[0-9a-f\-]{8,40})","name":"([^"]{1,60})"', src):
                names[cid.decode()] = nm.decode('utf-8', 'replace')
    for f in glob.glob(d + "/*.log"):
        raw = open(f, 'rb').read()
        for cid, nm in re.findall(rb'"id":"(cg-[0-9a-f\-]{8,40})","name":"([^"]{1,60})"', raw):
            names.setdefault(cid.decode(), nm.decode('utf-8', 'replace'))
    return names


if __name__ == "__main__":
    allnames = {}
    for t in sys.argv[1:]:
        nm = decode_dir(t)
        if nm:
            print(f"[{t}] {len(nm)} names: {nm}")
        allnames.update(nm)
    print("\n=== ALL RECOVERED NAMES ===")
    print(json.dumps(allnames, ensure_ascii=False, indent=2))
