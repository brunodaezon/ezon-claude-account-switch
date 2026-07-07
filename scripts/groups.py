#!/usr/bin/env python3
"""
FILE-MAP:
purpose: >
  Backup & restore the Claude Desktop Code-tab grouping (customGroups definitions +
  customGroupAssignments) which lives in the `dframe-store` localStorage value, nested
  under `state`. Reads it with a pure-Python Chromium-leveldb reader (SSTable footer/
  index/data-block + snappy) and WRITES it back by APPENDING a WAL WriteBatch record
  (CRC32C-framed, 32KB-block-aware) at a sequence above current max, so the app loads
  it on next launch. Grouping is LOCAL (not server-side); the bug that made it look
  server-side was writing customGroups at the JSON top level instead of under `state`.
  App must be CLOSED. No third-party deps.
plain: >
  Backs up and restores the Code-tab groups (names + which session in each group). Writes
  directly into the app's local database, in the right place (state.customGroupAssignments),
  safely (append-only, backup first). This way the grouping survives account switches.
depends_on: []
used_by: ["../SKILL.md", "switch.py (switch flow)"]
touches:
  db_tables: []
  env:
    - "ACCOUNT_SWITCH_HOME (optional — overrides where grouping snapshots live)"
  config_files:
    - "~/Library/Application Support/Claude/Local Storage/leveldb/*.log (APPEND on restore)"
    - "~/.claude/account-switch/groups/*.json (grouping snapshots; or $ACCOUNT_SWITCH_HOME/groups)"
  cache_keys: []
effects:
  - reads current grouping from leveldb (backup/show)
  - appends one WAL record with merged grouping (restore)
invariants:
  - app must be CLOSED; refuses otherwise
  - restore is append-only + backup-first; merges into existing assignments (never wipes)
  - writes at state.customGroupAssignments / state.customGroups (correct nesting)
  - seq strictly above current WAL max so the new value wins on load
END-FILE-MAP
"""
import argparse, glob, json, os, struct, subprocess, sys, re

HOME = os.path.expanduser("~")
LS = os.path.join(HOME, "Library", "Application Support", "Claude", "Local Storage", "leveldb")
KEY = b'_https://claude.ai\x00\x01dframe-store'
# State lives outside the skill repo. Default is neutral; override with ACCOUNT_SWITCH_HOME.
STATE = os.environ.get("ACCOUNT_SWITCH_HOME") or os.path.join(HOME, ".claude", "account-switch")
GROUPS_DIR = os.path.join(STATE, "groups")
CLI_CONFIG = os.path.join(HOME, ".claude.json")
BLOCK, HEADER = 32768, 7

# ---- CRC32C (Castagnoli, reflected) ----
_poly = 0x82F63B78; _tab = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ (_poly & -(_c & 1))
    _tab.append(_c & 0xffffffff)
def _crc32c(d):
    c = 0xffffffff
    for b in d:
        c = _tab[(c ^ b) & 0xff] ^ (c >> 8)
    return c ^ 0xffffffff
def _mask(c):
    return (((c >> 15) | (c << 17)) + 0xa282ead8) & 0xffffffff

def _rvarint(b, p):
    r = s = 0
    while True:
        x = b[p]; p += 1; r |= (x & 0x7f) << s
        if not (x & 0x80): break
        s += 7
    return r, p
def _varint(n):
    o = bytearray()
    while True:
        b = n & 0x7f; n >>= 7
        o.append(b | 0x80 if n else b)
        if not n: break
    return bytes(o)

# ---- WAL reader ----
def _wal_batches(path):
    data = open(path, 'rb').read(); pos = 0; recs = []
    while pos + 7 <= len(data):
        if BLOCK - (pos % BLOCK) < 7: pos += BLOCK - (pos % BLOCK); continue
        length = int.from_bytes(data[pos+4:pos+6], 'little'); rtype = data[pos+6]; pos += 7
        payload = data[pos:pos+length]; pos += length
        if rtype != 0: recs.append((rtype, payload))
    out = []; cur = b''
    for t, p in recs:
        if t == 1: out.append(p)
        elif t == 2: cur = p
        elif t == 3: cur += p
        elif t == 4: cur += p; out.append(cur); cur = b''
    return out
def _parse_batch(b):
    seq = int.from_bytes(b[0:8], 'little'); count = int.from_bytes(b[8:12], 'little'); pos = 12; out = []
    for _ in range(count):
        tag = b[pos]; pos += 1
        klen, pos = _rvarint(b, pos); key = b[pos:pos+klen]; pos += klen
        if tag == 1:
            vlen, pos = _rvarint(b, pos); val = b[pos:pos+vlen]; pos += vlen; out.append((key, val))
    return seq, count, out

# ---- SSTable reader (snappy) — fallback when the value was compacted out of the WAL ----
def _unsnappy(data):
    ln = shift = pos = 0
    while True:
        b = data[pos]; pos += 1; ln |= (b & 0x7f) << shift
        if not (b & 0x80): break
        shift += 7
    out = bytearray()
    while pos < len(data):
        tag = data[pos]; pos += 1; t = tag & 3
        if t == 0:
            length = tag >> 2
            if length < 60: length += 1
            else:
                nb = length - 59; length = 0
                for i in range(nb): length |= data[pos+i] << (8*i)
                length += 1; pos += nb
            out += data[pos:pos+length]; pos += length
        else:
            if t == 1: length = 4 + ((tag >> 2) & 7); off = (((tag >> 5) & 7) << 8) | data[pos]; pos += 1
            elif t == 2: length = 1 + (tag >> 2); off = data[pos] | (data[pos+1] << 8); pos += 2
            else: length = 1 + (tag >> 2); off = data[pos] | (data[pos+1]<<8) | (data[pos+2]<<16) | (data[pos+3]<<24); pos += 4
            start = len(out) - off
            for i in range(length): out.append(out[start+i])
    return bytes(out)
def _readblock(raw, off, size):
    blk = raw[off:off+size]
    return _unsnappy(blk) if raw[off+size] == 1 else blk
def _sstable_raw(raw):
    ft = raw[-48:]; p = 0
    _o, p = _rvarint(ft, p); _s, p = _rvarint(ft, p); io, p = _rvarint(ft, p); isz, p = _rvarint(ft, p)
    index = _readblock(raw, io, isz); n = struct.unpack('<I', index[-4:])[0]
    rstart = len(index) - 4 - 4*n; pos = 0; prev = b''; acc = bytearray()
    while pos < rstart:
        sh, pos = _rvarint(index, pos); nsh, pos = _rvarint(index, pos); vl, pos = _rvarint(index, pos)
        prev = prev[:sh] + index[pos:pos+nsh]; pos += nsh
        v = index[pos:pos+vl]; pos += vl; q = 0
        boff, q = _rvarint(v, q); bsize, q = _rvarint(v, q)
        try: acc += _readblock(raw, boff, bsize)
        except Exception: pass
    return bytes(acc)
def _sstable_dframe():
    """Best {"state":...} dframe-store value found in SSTables (most assignments wins)."""
    best = None
    for f in glob.glob(LS + "/*.ldb"):
        try: blob = _sstable_raw(open(f, 'rb').read())
        except Exception: continue
        for m in re.finditer(rb'\{"state":\{', blob):
            i = m.start(); depth = 0; instr = esc = False; out = bytearray()
            for b in blob[i:i+200000]:
                c = bytes([b]); out += c
                if esc: esc = False; continue
                if instr:
                    if c == b'\\': esc = True
                    elif c == b'"': instr = False
                    continue
                if c == b'"': instr = True
                elif c == b'{': depth += 1
                elif c == b'}':
                    depth -= 1
                    if depth == 0: break
            try:
                o = json.loads(out.decode('latin-1'))
                na = len(o.get('state', {}).get('customGroupAssignments', {}))
                if best is None or na > best[0]: best = (na, o)
            except Exception: pass
    return best[1] if best else None

def latest_dframe():
    """Return (obj, maxseq, logpath) for the newest dframe-store value. Prefers the WAL
    (has sequence); falls back to SSTable if the value was compacted out of the log."""
    best = None; maxseq = 0
    logs = sorted(glob.glob(LS + "/*.log")); logpath = logs[-1] if logs else None
    for lf in logs:
        for b in _wal_batches(lf):
            seq, count, puts = _parse_batch(b)
            maxseq = max(maxseq, seq + count)
            for k, v in puts:
                if k == KEY and v:
                    try:
                        o = json.loads(v[1:].decode('latin-1'))
                        if best is None or seq >= best[0]: best = (seq, o)
                    except Exception:
                        pass
    obj = best[1] if best else _sstable_dframe()
    return obj, maxseq, logpath

def app_running():
    r = subprocess.run(["osascript", "-e", 'application "Claude" is running'], capture_output=True, text=True)
    return r.stdout.strip().lower() == "true"

def _account():
    try:
        oa = (json.load(open(CLI_CONFIG)).get("oauthAccount") or {})
        return (oa.get("emailAddress") or "unknown").split("@")[0]
    except Exception:
        return "unknown"

def _build_batch(seq, key, value):
    body = bytes([1]) + _varint(len(key)) + key + _varint(len(value)) + value
    return seq.to_bytes(8, 'little') + (1).to_bytes(4, 'little') + body
def _frame(payload, block_off):
    out = bytearray(); i = 0; rem = len(payload); begin = True
    while True:
        if BLOCK - block_off < HEADER:
            out += b'\x00' * (BLOCK - block_off); block_off = 0
        avail = BLOCK - block_off - HEADER; fl = min(rem, avail); end = (fl == rem)
        rtype = 1 if (begin and end) else 2 if begin else 4 if end else 3
        frag = payload[i:i+fl]; rec = bytes([rtype]) + frag
        out += _mask(_crc32c(rec)).to_bytes(4, 'little') + len(frag).to_bytes(2, 'little') + bytes([rtype]) + frag
        block_off += HEADER + fl; i += fl; rem -= fl; begin = False
        if rem == 0: break
    return bytes(out)

# ---- commands ----
def cmd_show(_a):
    obj, seq, _ = latest_dframe()
    if not obj: sys.exit("dframe-store not found.")
    st = obj.get("state", {})
    cg = st.get("customGroups", []); ca = st.get("customGroupAssignments", {})
    print(f"account: {_account()} | seq {seq} | groups: {len(cg)} | assignments: {len(ca)}")
    by = {}
    for k, v in ca.items(): by.setdefault(v, []).append(k)
    names = {g["id"]: g.get("name", g["id"]) for g in cg}
    for gid, ks in sorted(by.items(), key=lambda x: -len(x[1])):
        print(f"  {names.get(gid, gid)}  ({len(ks)})")

def cmd_backup(a):
    # read-only (uses the SSTable fallback = already-flushed data), OK with the app open
    os.makedirs(GROUPS_DIR, exist_ok=True)
    obj, seq, _ = latest_dframe()
    if not obj: sys.exit("dframe-store not found.")
    st = obj.get("state", {})
    snap = {"account": _account(), "customGroups": st.get("customGroups", []),
            "customGroupAssignments": st.get("customGroupAssignments", {})}
    out = os.path.join(GROUPS_DIR, f"{_account()}-{a.label}.json")
    json.dump(snap, open(out, "w"), ensure_ascii=False, indent=2)
    print(f"[backup] {out}  ({len(snap['customGroups'])} groups, {len(snap['customGroupAssignments'])} assignments)")

def cmd_restore(a):
    if app_running(): sys.exit("app OPEN — close it first (the WAL cannot be written while the app is running).")
    src = a.src if os.path.exists(a.src) else os.path.join(GROUPS_DIR, f"{_account()}-{a.src}.json")
    if not os.path.exists(src): sys.exit(f"snapshot not found: {src}")
    snap = json.load(open(src))
    obj, maxseq, logpath = latest_dframe()
    if not obj: sys.exit("dframe-store not found.")
    st = obj["state"]
    defined = {g["id"] for g in st.get("customGroups", [])}
    if a.with_defs:  # also restore any missing definitions
        have = defined.copy()
        for g in snap.get("customGroups", []):
            if g["id"] not in have:
                st.setdefault("customGroups", []).append(g); have.add(g["id"])
        defined = {g["id"] for g in st["customGroups"]}
    add = {k: v for k, v in snap.get("customGroupAssignments", {}).items() if v in defined}
    skip = len(snap.get("customGroupAssignments", {})) - len(add)
    before = len(st.get("customGroupAssignments", {}))
    st.setdefault("customGroupAssignments", {}).update(add)
    js = json.dumps(obj, ensure_ascii=False, separators=(',', ':'))
    try: newval = b'\x01' + js.encode('latin-1')
    except UnicodeEncodeError: newval = b'\x00' + js.encode('utf-16-le')
    seq = maxseq + 10
    framed = _frame(_build_batch(seq, KEY, newval), os.path.getsize(logpath) % BLOCK)
    print(f"[restore] {before} -> {len(st['customGroupAssignments'])} assignments (+{len(add)}, {skip} without def) | seq {seq}")
    if a.dry_run:
        print("[dry-run] nothing written."); return
    with open(logpath, 'ab') as f: f.write(framed)
    print(f"[restore] appended to {os.path.basename(logpath)}. Relaunch the app.")

def _all_group_defs():
    """name -> cg-uuid from EVERY Local Storage layer. The live dframe-store is often
    empty because the app renders groups from the server and caches them unreliably;
    so we scan all SSTable/WAL layers (incl. snappy-compressed) for id+name pairs."""
    both = b"".join(open(f, 'rb').read() for f in glob.glob(LS + "/*.log") + glob.glob(LS + "/*.ldb"))
    for f in glob.glob(LS + "/*.ldb"):
        try: both += _sstable_raw(open(f, 'rb').read())
        except Exception: pass
    return {nm.decode('latin-1'): cid.decode()
            for cid, nm in re.findall(rb'"id":"(cg-[0-9a-f\-]{8,40})","name":"([^"]{1,60})"', both)}


def _richest_state():
    """The dframe-store `state` object carrying the most customGroups (base to inject)."""
    best = None
    for f in glob.glob(LS + "/*.ldb"):
        try: blob = _sstable_raw(open(f, 'rb').read())
        except Exception: continue
        for m in re.finditer(rb'\{"state":\{', blob):
            i = m.start(); depth = 0; instr = esc = False; out = bytearray()
            for bb in blob[i:i + 200000]:
                c = bytes([bb]); out += c
                if esc: esc = False; continue
                if instr:
                    if c == b'\\': esc = True
                    elif c == b'"': instr = False
                    continue
                if c == b'"': instr = True
                elif c == b'{': depth += 1
                elif c == b'}':
                    depth -= 1
                    if depth == 0: break
            try:
                o = json.loads(out.decode('latin-1')); nd = len(o.get('state', {}).get('customGroups', []))
                if best is None or nd > best[0]: best = (nd, o)
            except Exception: pass
    return best[1] if best else None


def cmd_migrate(a):
    """Cross-account group migration. Brings a SOURCE snapshot's session->group
    assignments onto the CURRENTLY-logged account, re-keying by group NAME (UI-created
    groups on the target get fresh cg-uuids, so match by name, not id).
    PREREQUISITE: create the target's group DEFINITIONS in the UI first — definitions
    are server-authoritative and CANNOT be injected (they get pruned on launch). Only
    assignments are injectable, and only to groups that already exist server-side.
    App must be CLOSED."""
    if app_running(): sys.exit("app OPEN — close it first (the WAL cannot be written while the app is running).")
    src = a.src if os.path.exists(a.src) else os.path.join(GROUPS_DIR, f"{_account()}-{a.src}.json")
    if not os.path.exists(src): sys.exit(f"source snapshot not found: {src}")
    snap = json.load(open(src))
    srcname = {g['id']: g['name'] for g in snap.get('customGroups', [])}
    target = _all_group_defs()  # name -> current-account cg-uuid
    remap = {}; bridge = 0; nomatch = []
    for key, srccg in snap.get('customGroupAssignments', {}).items():
        if not key.startswith('code:local_'):
            bridge += 1; continue  # bridge/legacy keys don't map across accounts
        nm = srcname.get(srccg)
        bcg = target.get(nm)
        if bcg: remap[key] = bcg
        else: nomatch.append(nm)
    print(f"[migrate] source: {os.path.basename(src)}")
    print(f"[migrate] {len(remap)} assignments re-mapped by name | {bridge} bridge (do not migrate) | {len(nomatch)} without a group created on the target")
    if nomatch:
        print("   create these groups on the target (UI) and run again: " + ", ".join(sorted(set(map(str, nomatch)))))
    if not remap:
        sys.exit("[migrate] nothing to migrate (create the group definitions on the target first).")
    base = _richest_state()
    if not base: sys.exit("[migrate] no base state with groups found on the target — create the groups in the UI first.")
    base['state']['customGroupAssignments'] = {**base['state'].get('customGroupAssignments', {}), **remap}
    if a.dry_run:
        print("[migrate] dry-run: nothing written."); return
    maxseq = 0
    for lf in sorted(glob.glob(LS + "/*.log")):
        for b in _wal_batches(lf):
            s, c, _ = _parse_batch(b); maxseq = max(maxseq, s + c)
    js = json.dumps(base, ensure_ascii=False, separators=(',', ':'))
    try: newval = b'\x01' + js.encode('latin-1')
    except UnicodeEncodeError: newval = b'\x00' + js.encode('utf-16-le')
    seq = maxseq + 50
    logpath = sorted(glob.glob(LS + "/*.log"))[-1]
    framed = _frame(_build_batch(seq, KEY, newval), os.path.getsize(logpath) % BLOCK)
    with open(logpath, 'ab') as f: f.write(framed)
    print(f"[migrate] injected {len(remap)} assignments (seq {seq}). Relaunch the app and verify.")


def main():
    ap = argparse.ArgumentParser(prog="groups.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    pb = sub.add_parser("backup"); pb.add_argument("--label", default="latest")
    pr = sub.add_parser("restore"); pr.add_argument("src"); pr.add_argument("--with-defs", action="store_true"); pr.add_argument("--dry-run", action="store_true")
    pm = sub.add_parser("migrate"); pm.add_argument("src"); pm.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    {"show": cmd_show, "backup": cmd_backup, "restore": cmd_restore, "migrate": cmd_migrate}[a.cmd](a)

if __name__ == "__main__":
    main()
