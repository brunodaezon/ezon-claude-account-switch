#!/usr/bin/env python3
"""
FILE-MAP:
purpose: >
  Reversibly migrate Claude Desktop (CCD) session metadata between Anthropic accounts on
  the SAME Mac. Each account has its own metadata store at claude-code-sessions/<acct>/<org>/
  and local-agent-mode-sessions/<acct>/<org>/ (light JSON carrying `cliSessionId`); the real
  conversation transcript lives at ~/.claude/projects/<cwd>/<cliSessionId>.jsonl and is shared
  across accounts. This CLI mirrors the per-account JSONs through a canonical master store
  (union, newest-wins) so switching the logged-in account keeps every session visible +
  resumable, both ways, on demand. Subcommands: status/backup/doctor/pull/push/resume-sheet/test-one.
plain: >
  Switching the logged-in account in the Claude app makes the session list disappear, but the
  history stays on disk. This tool copies the session metadata to the new account (and back),
  without losing anything, and generates a `claude -r` sheet as a guaranteed fallback.
depends_on: []
used_by:
  - ../SKILL.md
  - "(entry point — invoked on demand by the account-switch skill / user)"
touches:
  db_tables: []
  env:
    - "ACCOUNT_SWITCH_HOME (optional — overrides where state/backups/master live)"
  config_files:
    - "~/Library/Application Support/Claude/claude-code-sessions/<acct>/<org>/local_*.json"
    - "~/Library/Application Support/Claude/local-agent-mode-sessions/<acct>/<org>/local_*.json"
    - "~/.claude.json"
    - "~/.claude/account-switch/master/  (or $ACCOUNT_SWITCH_HOME/master/)"
    - "~/Library/Application Support/Claude/Local Storage/  (Code-tab grouping / UI layout)"
  cache_keys: []
effects:
  - copies CCD session metadata into the target account store leaf (additive, non-destructive)
  - writes tar.gz backups under ~/.claude/account-switch/backups/ (or $ACCOUNT_SWITCH_HOME)
  - quits/launches the Claude desktop app via osascript/open when asked
  - snapshots/restores the app's Local Storage (Code-tab grouping + UI layout), app-closed
invariants:
  - never edits or deletes ~/.claude/projects transcripts (single source of truth for history)
  - never copies OAuth tokens or secrets; only session metadata JSON moves
  - push refuses while the Claude app is running (avoids Electron clobber on exit)
  - push is additive and backup-first; never deletes the target account's own sessions
  - master is the union of all sessions, newest-wins by lastActivityAt
END-FILE-MAP

Sections: [paths] [io] [detect] [master] [reports] [cli]
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import datetime, timezone

# ---------------------------------------------------------------- [paths]
HOME = os.path.expanduser("~")
CCD_ROOT = os.path.join(HOME, "Library", "Application Support", "Claude")
STORES = ["claude-code-sessions", "local-agent-mode-sessions"]
PROJECTS = os.path.join(HOME, ".claude", "projects")
CLI_CONFIG = os.path.join(HOME, ".claude.json")

# State lives outside the skill repo. Default is neutral (~/.claude/account-switch);
# override with the ACCOUNT_SWITCH_HOME env var to relocate it anywhere.
STATE = os.environ.get("ACCOUNT_SWITCH_HOME") or os.path.join(HOME, ".claude", "account-switch")
MASTER = os.path.join(STATE, "master")
BACKUPS = os.path.join(STATE, "backups")
INDEX = os.path.join(MASTER, "index.json")
LOCAL_STORAGE = os.path.join(CCD_ROOT, "Local Storage")
UI_STATE = os.path.join(STATE, "ui-state")
ACCOUNTS = os.path.join(STATE, "accounts.json")


def _ts():
    return datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")


def ensure_dirs():
    for d in (STATE, MASTER, BACKUPS):
        os.makedirs(d, exist_ok=True)
    for s in STORES:
        os.makedirs(os.path.join(MASTER, s), exist_ok=True)


# ---------------------------------------------------------------- [io]
def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- [detect]
def iter_leaves(store):
    """Yield (acct, org, leaf_path) for each <acct>/<org> under a store."""
    base = os.path.join(CCD_ROOT, store)
    if not os.path.isdir(base):
        return
    for acct in sorted(os.listdir(base)):
        ap = os.path.join(base, acct)
        if not os.path.isdir(ap):
            continue
        for org in sorted(os.listdir(ap)):
            op = os.path.join(ap, org)
            if os.path.isdir(op):
                yield acct, org, op


def leaf_sessions(leaf_path):
    return sorted(glob.glob(os.path.join(leaf_path, "local_*.json")))


def all_leaves():
    """All (store, acct, org, path, mtime, count) across stores."""
    out = []
    for store in STORES:
        for acct, org, path in iter_leaves(store):
            files = leaf_sessions(path)
            mtime = max([os.path.getmtime(f) for f in files], default=os.path.getmtime(path))
            out.append(dict(store=store, acct=acct, org=org, path=path,
                            mtime=mtime, count=len(files)))
    return out


def account_leaf_keys():
    """Distinct (acct, org) pairs seen across stores, with aggregate mtime/count."""
    agg = {}
    for lf in all_leaves():
        k = (lf["acct"], lf["org"])
        a = agg.setdefault(k, dict(acct=lf["acct"], org=lf["org"], mtime=0, count=0))
        a["mtime"] = max(a["mtime"], lf["mtime"])
        a["count"] += lf["count"]
    return sorted(agg.values(), key=lambda a: a["mtime"], reverse=True)


def current_cli_account():
    """(acct, org, email) from ~/.claude.json oauthAccount, or (None,None,None)."""
    d = read_json(CLI_CONFIG, {}) or {}
    oa = d.get("oauthAccount") or {}
    return oa.get("accountUuid"), oa.get("organizationUuid"), oa.get("emailAddress")


def app_running():
    """True iff the Claude DESKTOP app is running. Uses AppleScript (robust) with a
    pgrep fallback — this guard MUST be reliable or we could write leveldb / session
    JSONs under a live app and corrupt them. Note: the Terminal `claude` CLI is a
    separate process and does NOT count as app "Claude"."""
    try:
        r = subprocess.run(["osascript", "-e", 'application "Claude" is running'],
                           capture_output=True, text=True)
        out = (r.stdout or "").strip().lower()
        if out in ("true", "false"):
            return out == "true"
    except Exception:
        pass
    try:
        r = subprocess.run(["pgrep", "-f", "/Applications/Claude.app/Contents/MacOS/Claude"],
                           capture_output=True, text=True)
        return bool(r.stdout.strip())
    except Exception:
        return False


def quit_app():
    subprocess.run(["osascript", "-e", 'quit app "Claude"'], capture_output=True)
    for _ in range(20):
        if not app_running():
            return True
        time.sleep(0.5)
    return not app_running()


def launch_app():
    subprocess.run(["open", "-a", "Claude"], capture_output=True)


def resolve_leaf(store, acct, org):
    return os.path.join(CCD_ROOT, store, acct, org)


import re
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


# ---------------------------------------------------------------- [accounts registry]
def load_accounts():
    return (read_json(ACCOUNTS, {"accounts": []}) or {"accounts": []}).get("accounts", [])


def save_accounts(accts):
    ensure_dirs()
    write_json(ACCOUNTS, {"accounts": accts})


def find_account(label):
    for a in load_accounts():
        if a.get("label") == label:
            return a
    return None


def pick_target(to):
    """Resolve --to into (acct, org). Accepts a registered label, 'auto', an
    accountUuid, or 'acct/org'. Registered labels are the friendly way to switch
    when you juggle several accounts."""
    a = find_account(to) if to else None
    if a:
        return a["accountUuid"], a["orgUuid"]
    keys = account_leaf_keys()
    if to and to != "auto":
        if "/" in to:
            x, o = to.split("/", 1)
            return x, o
        matches = [k for k in keys if k["acct"] == to]
        if not matches:
            sys.exit(f"[push] target '{to}' is neither a registered label nor a known accountUuid. "
                     "Run `accounts list`. Seen: " + ", ".join(k['acct'][:8] for k in keys))
        return matches[0]["acct"], matches[0]["org"]
    real = [k for k in keys if _UUID.match(k["acct"])]
    if not real:
        sys.exit("[push] no real account leaf found.")
    return real[0]["acct"], real[0]["org"]


# ---------------------------------------------------------------- [master]
def load_index():
    return read_json(INDEX, {}) or {}


def pull(from_="all"):
    """Merge live account leaves into master/ (newest-wins by lastActivityAt)."""
    ensure_dirs()
    idx = load_index()
    cli_acct, cli_org, cli_email = current_cli_account()
    added = updated = 0
    leaves = all_leaves()
    if from_ and from_ not in ("all", "auto"):
        leaves = [lf for lf in leaves if lf["acct"] == from_ or f"{lf['acct']}/{lf['org']}" == from_]
    elif from_ == "auto":
        keys = account_leaf_keys()
        if keys:
            top = keys[0]
            leaves = [lf for lf in leaves if lf["acct"] == top["acct"] and lf["org"] == top["org"]]
    for lf in leaves:
        for src in leaf_sessions(lf["path"]):
            meta = read_json(src, {}) or {}
            sid = meta.get("sessionId") or os.path.basename(src)[:-5]
            la = meta.get("lastActivityAt", 0)
            prev = idx.get(sid)
            if prev and prev.get("lastActivityAt", -1) >= la and prev.get("store") == lf["store"]:
                continue  # master already has newer/equal
            dst = os.path.join(MASTER, lf["store"], os.path.basename(src))
            shutil.copy2(src, dst)
            email = cli_email if lf["acct"] == cli_acct else None
            idx[sid] = dict(store=lf["store"], cliSessionId=meta.get("cliSessionId"),
                            cwd=meta.get("cwd"), title=meta.get("title"),
                            lastActivityAt=la, isArchived=meta.get("isArchived", False),
                            model=meta.get("model"), origin_acct=lf["acct"],
                            origin_org=lf["org"], source_email=email, pulled_at=_ts())
            if prev:
                updated += 1
            else:
                added += 1
    write_json(INDEX, idx)
    print(f"[pull] master now holds {len(idx)} sessions  (+{added} new, {updated} refreshed)")
    return idx


def push(to="auto", dry_run=False, only=None, do_quit=False, relaunch=False, yes=False):
    """Mirror master/ into the target account leaf. Non-destructive; backup first."""
    ensure_dirs()
    idx = load_index()
    if not idx:
        sys.exit("[push] master is empty — run `pull` first (while logged into the source account).")
    acct, org = pick_target(to)
    cli_acct, cli_org, cli_email = current_cli_account()
    who = cli_email if acct == cli_acct else "(unknown / not the CLI account)"
    print(f"[push] target account leaf: {acct}/{org}  email={who}")

    if app_running():
        if do_quit:
            print("[push] quitting Claude app…")
            if not quit_app():
                sys.exit("[push] could not quit Claude — quit it manually and retry.")
        else:
            sys.exit("[push] Claude app is RUNNING. Quit it first (or pass --quit). "
                     "Electron rewrites the session folder on exit and would clobber the copy.")

    plan = []
    for sid, info in idx.items():
        if only and sid != only:
            continue
        store = info["store"]
        src = os.path.join(MASTER, store, sid + ".json")
        if not os.path.exists(src):
            # fall back to any file whose basename starts with sid
            cand = glob.glob(os.path.join(MASTER, store, sid + "*.json"))
            src = cand[0] if cand else None
        if not src:
            continue
        dst = os.path.join(resolve_leaf(store, acct, org), os.path.basename(src))
        plan.append((sid, src, dst, info))

    if not plan:
        sys.exit("[push] nothing to push (check --only id).")

    print(f"[push] {len(plan)} session(s) -> {acct}/{org}")
    if dry_run:
        for sid, src, dst, info in plan:
            state = "OVERWRITE" if os.path.exists(dst) else "NEW"
            print(f"  {state:9} {sid}  «{(info.get('title') or '')[:48]}»")
        print("[push] dry-run only — nothing written.")
        return

    # backup target leaves before writing
    ts = _ts()
    for store in {info["store"] for _, _, _, info in plan}:
        leaf = resolve_leaf(store, acct, org)
        if os.path.isdir(leaf) and leaf_sessions(leaf):
            bpath = os.path.join(BACKUPS, f"target-{store}-{acct[:8]}-{ts}.tgz")
            with tarfile.open(bpath, "w:gz") as t:
                t.add(leaf, arcname=os.path.basename(leaf))

    for sid, src, dst, info in plan:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    print(f"[push] wrote {len(plan)} session file(s). Target backup(s) in {BACKUPS}")

    if relaunch:
        print("[push] relaunching Claude…")
        launch_app()
    else:
        print("[push] launch Claude and check the session list.")


# ---------------------------------------------------------------- [reports]
def _transcript_index():
    """Map cliSessionId -> transcript path. Covers the top-level project store AND
    the nested transcripts that agent-mode sessions keep inside their own dir."""
    idx = {}
    roots = [os.path.join(PROJECTS, "**", "*.jsonl"),
             os.path.join(CCD_ROOT, "local-agent-mode-sessions", "**", "*.jsonl")]
    for pat in roots:
        for p in glob.glob(pat, recursive=True):
            idx.setdefault(os.path.basename(p)[:-6], p)
    return idx


def resume_sheet(out_md=None):
    """Lossless fallback: `cd <cwd> && claude -r <cliSessionId>` per session."""
    ensure_dirs()
    idx = load_index()
    if not idx:
        idx = pull()
    tx = _transcript_index()
    rows = sorted(idx.items(), key=lambda kv: kv[1].get("lastActivityAt", 0), reverse=True)
    out_md = out_md or os.path.join(STATE, "resume-sheet.md")
    lines = ["# Resume sheet — lossless (`claude -r`)", "",
             f"_Generated {_ts()} · {len(rows)} sessions · transcripts are shared across accounts_", ""]
    missing = 0
    for sid, info in rows:
        cid = info.get("cliSessionId")
        cwd = info.get("cwd") or "?"
        title = info.get("title") or "(untitled)"
        has = "✅" if cid in tx else "⚠️ transcript-not-found"
        if cid not in tx:
            missing += 1
        lines += [f"## {title}",
                  f"- session: `{sid}`  ·  store: `{info.get('store')}`  ·  {has}",
                  f"- resume:\n```bash\ncd \"{cwd}\" && claude -r \"{cid}\"\n```", ""]
    write_json(os.path.join(STATE, "inventory.json"), idx)
    with open(out_md, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"[resume-sheet] {out_md}  ({len(rows)} sessions, {missing} missing transcript)")
    return out_md


def status():
    ensure_dirs()
    cli_acct, cli_org, cli_email = current_cli_account()
    print("== Claude Desktop account-switch — status ==")
    print(f"CLI-logged account (~/.claude.json): {cli_email}  {cli_acct}/{cli_org}")
    print(f"app running: {app_running()}")
    print("\n-- account leaves in the CCD store --")
    for k in account_leaf_keys():
        tag = "  <- CLI account" if k["acct"] == cli_acct else ""
        mt = datetime.fromtimestamp(k["mtime"]).strftime("%Y-%m-%d %H:%M")
        print(f"  {k['acct']}/{k['org']}  sessions={k['count']:3d}  last={mt}{tag}")
    idx = load_index()
    print(f"\nmaster/: {len(idx)} sessions")
    last = read_json(os.path.join(STATE, '.last-backup'))  # noqa (informational)
    print(f"backups dir: {BACKUPS}")


def backup():
    ensure_dirs()
    ts = _ts()
    bpath = os.path.join(BACKUPS, f"ccd-stores-{ts}.tgz")
    with tarfile.open(bpath, "w:gz") as t:
        for s in STORES:
            p = os.path.join(CCD_ROOT, s)
            if os.path.isdir(p):
                t.add(p, arcname=s)
    print(f"[backup] {bpath}  ({os.path.getsize(bpath)//1024} KB)")


def doctor():
    ensure_dirs()
    print("== doctor ==")
    print(f"CCD root exists : {os.path.isdir(CCD_ROOT)}")
    print(f"projects dir    : {os.path.isdir(PROJECTS)}")
    leaves = account_leaf_keys()
    print(f"account leaves  : {len(leaves)}")
    idx = pull()  # refresh master from whatever is live
    tx = _transcript_index()
    miss = [sid for sid, i in idx.items() if i.get('cliSessionId') not in tx]
    print(f"sessions total  : {len(idx)}")
    print(f"transcripts OK  : {len(idx)-len(miss)} / {len(idx)}")
    if miss:
        print(f"  missing transcript for {len(miss)} session(s): {miss[:5]}{'…' if len(miss)>5 else ''}")


def ui_capture(label="good"):
    """Snapshot the whole Local Storage dir (Code-tab grouping, pinnedOrder, sidebar
    width…) while the app is CLOSED. localStorage is origin-scoped, so one snapshot
    serves every account. Run this when your groups look the way you want."""
    ensure_dirs()
    os.makedirs(UI_STATE, exist_ok=True)
    if app_running():
        sys.exit("[ui] Claude app is RUNNING. Quit it first (leveldb must be closed to copy safely).")
    if not os.path.isdir(LOCAL_STORAGE):
        sys.exit(f"[ui] not found: {LOCAL_STORAGE}")
    ts = _ts()
    snap = os.path.join(UI_STATE, f"local-storage-{label}")
    if os.path.isdir(snap):
        shutil.rmtree(snap)
    shutil.copytree(LOCAL_STORAGE, snap)
    shutil.make_archive(os.path.join(BACKUPS, f"local-storage-{ts}"), "gztar",
                        root_dir=CCD_ROOT, base_dir="Local Storage")
    print(f"[ui] captured Local Storage -> {snap}  (archive: backups/local-storage-{ts}.tar.gz)")


def ui_restore(label="good"):
    """Restore a captured Local Storage snapshot (app CLOSED). Backs up the current one
    first. Never touches Cookies / IndexedDB / auth — only the UI layout store."""
    ensure_dirs()
    if app_running():
        sys.exit("[ui] Claude app is RUNNING. Quit it first (leveldb must be closed to write safely).")
    snap = os.path.join(UI_STATE, f"local-storage-{label}")
    if not os.path.isdir(snap):
        sys.exit(f"[ui] no snapshot '{label}' at {snap} — run `ui capture` first.")
    ts = _ts()
    if os.path.isdir(LOCAL_STORAGE):
        shutil.make_archive(os.path.join(BACKUPS, f"local-storage-before-restore-{ts}"),
                            "gztar", root_dir=CCD_ROOT, base_dir="Local Storage")
        shutil.rmtree(LOCAL_STORAGE)
    shutil.copytree(snap, LOCAL_STORAGE)
    print(f"[ui] restored Local Storage from '{label}'. Launch Claude and check the Code-tab groups.")


def _fmt_ms(ms):
    try:
        return datetime.fromtimestamp((ms or 0) / 1000).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


def report(out=None):
    """Self-contained HTML inventory + switch workflow. Opens in the browser."""
    import html as _html
    ensure_dirs()
    idx = load_index()
    if not idx:
        idx = pull()
    tx = _transcript_index()
    _, _, cli_email = current_cli_account()
    rows = sorted(idx.items(), key=lambda kv: kv[1].get("lastActivityAt", 0), reverse=True)
    fg = [r for r in rows if r[1].get("store") == "claude-code-sessions"]
    am = [r for r in rows if r[1].get("store") != "claude-code-sessions"]
    ok = sum(1 for _, i in rows if i.get("cliSessionId") in tx)

    def trows(items):
        out = []
        for sid, i in items:
            cid = i.get("cliSessionId") or ""
            cwd = i.get("cwd") or ""
            proj = os.path.basename(cwd.rstrip("/")) or cwd
            has = "✅" if cid in tx else "—"
            cmd = f'cd "{cwd}" && claude -r "{cid}"'
            out.append(
                f"<tr><td>{_html.escape(i.get('title') or '(untitled)')}</td>"
                f"<td class=mono>{_html.escape(proj)}</td>"
                f"<td>{_html.escape(i.get('model') or '')}</td>"
                f"<td>{_fmt_ms(i.get('lastActivityAt'))}</td>"
                f"<td style='text-align:center'>{has}</td>"
                f"<td><code class=cmd>{_html.escape(cmd)}</code></td></tr>")
        return "\n".join(out)

    css = """
    :root{--bg:#0f1115;--card:#171a21;--bd:#262b36;--fg:#e6e9ef;--mut:#9aa4b2;--acc:#f9a03f;--ok:#7ee787}
    *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
    font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;padding:32px;max-width:1200px;margin:auto}
    h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 10px;color:var(--acc)}
    .sub{color:var(--mut);margin-bottom:20px}
    .cards{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
    .c{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px 16px;min-width:120px}
    .c b{font-size:24px;display:block}.c span{color:var(--mut);font-size:12px}
    ol{padding-left:20px}ol li{margin:6px 0}
    table{width:100%;border-collapse:collapse;margin-top:8px;font-size:13px}
    th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--bd);vertical-align:top}
    th{color:var(--mut);font-weight:600;position:sticky;top:0;background:var(--bg)}
    .mono,code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
    .cmd{font-size:11px;color:var(--ok);word-break:break-all}
    .box{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:14px 18px}
    .warn{border-left:3px solid var(--acc);padding-left:14px;color:#ffd8a8}
    """
    doc = f"""<!doctype html><html lang=en><head><meta charset=utf-8>
    <meta name=viewport content="width=device-width,initial-scale=1">
    <title>account-switch · session inventory</title><style>{css}</style></head><body>
    <h1>Claude Desktop — reversible account switch</h1>
    <div class=sub>current account: <b>{_html.escape(cli_email or '?')}</b> · generated {_ts()}</div>
    <div class=cards>
      <div class=c><b>{len(rows)}</b><span>sessions in master</span></div>
      <div class=c><b>{len(fg)}</b><span>foreground</span></div>
      <div class=c><b>{len(am)}</b><span>agent-mode</span></div>
      <div class=c><b>{ok}/{len(rows)}</b><span>transcript on disk</span></div>
    </div>
    <div class=box warn>The full history lives at <code>~/.claude/projects/&lt;cwd&gt;/&lt;cliSessionId&gt;.jsonl</code>,
    shared across accounts — <b>nothing is lost on a switch</b>. This list is the metadata the app shows;
    the command column is the guaranteed fallback via <code>claude -r</code>.</div>

    <h2>How to switch accounts (reversible, A ↔ B)</h2>
    <div class=box><ol>
      <li><code>switch.py pull</code> — capture the current account's state into master.</li>
      <li><code>switch.py backup</code> — .tgz snapshot of the stores.</li>
      <li>Quit the Claude app and log into <b>account B</b>; open the app once (creates account B's folder) and quit.</li>
      <li><code>switch.py test-one &lt;sessionId&gt; --to auto --relaunch</code> — migrate <b>1</b> session; confirm it shows up and resumes.</li>
      <li>Worked → <code>switch.py push --to auto --quit --relaunch</code> migrates them all.</li>
      <li>To go back: under B run <code>pull</code>, log into account A, <code>push --to auto</code>. State comes over up to date.</li>
    </ol></div>

    <h2>Foreground sessions ({len(fg)})</h2>
    <table><thead><tr><th>Title</th><th>Project</th><th>Model</th><th>Last activity</th><th>hist</th><th>Resume (lossless)</th></tr></thead>
    <tbody>{trows(fg)}</tbody></table>

    <h2>Agent-mode sessions ({len(am)})</h2>
    <table><thead><tr><th>Title</th><th>Project</th><th>Model</th><th>Last activity</th><th>hist</th><th>Resume</th></tr></thead>
    <tbody>{trows(am)}</tbody></table>
    </body></html>"""
    out = out or os.path.join(STATE, "inventory.html")
    with open(out, "w", encoding="utf-8") as f:
        f.write(doc)
    print(f"[report] {out}")
    return out


# ---------------------------------------------------------------- [accounts + guide]
def cmd_accounts(action, label=None, email=None):
    """Registry of switchable accounts so multi-account users switch by friendly
    label instead of raw UUIDs. Build it by logging into each account once (in the
    app or CLI) and running `accounts register <label>`."""
    accts = load_accounts()
    if action == "list":
        cur_acct, _, _ = current_cli_account()
        reg = {a["accountUuid"] for a in accts}
        print("== registered accounts ==")
        if not accts:
            print("  (none — log into each account and run `accounts register <label>`)")
        for a in accts:
            here = "  <- logged in now" if a["accountUuid"] == cur_acct else ""
            print(f"  {a['label']:14} {(a.get('email') or '?'):34} {a['accountUuid'][:8]}/{a['orgUuid'][:8]}{here}")
        unreg = [k for k in account_leaf_keys() if _UUID.match(k["acct"]) and k["acct"] not in reg]
        if unreg:
            print("\n== detected on disk but NOT registered (log in and run register) ==")
            for k in unreg:
                print(f"  {k['acct'][:8]}/{k['org'][:8]}  sessions={k['count']}")
        return
    if action == "register":
        if not label:
            sys.exit("usage: accounts register <label> [--email X]  (while logged into the account to register)")
        acct, org, oa_email = current_cli_account()
        if not acct:
            sys.exit("could not detect the logged-in account in ~/.claude.json. Log the CLI/app into the account to register.")
        accts = [a for a in accts if a["label"] != label and a["accountUuid"] != acct]
        accts.append({"label": label, "email": email or oa_email,
                      "accountUuid": acct, "orgUuid": org, "added": _ts()})
        save_accounts(accts)
        print(f"[accounts] registered '{label}' = {email or oa_email} ({acct[:8]}/{org[:8]})")
        return
    if action == "remove":
        if not label:
            sys.exit("usage: accounts remove <label>")
        save_accounts([a for a in accts if a["label"] != label])
        print(f"[accounts] removed '{label}'")


def cmd_guide(to=None):
    """Print the exact, ordered runbook — WHERE to run each step and whether the app
    must be open or closed. The two classic mistakes: running a write while the app
    is open (corrupts leveldb), and running these from the app's own terminal
    (quitting the app kills your session)."""
    _, _, cur_email = current_cli_account()
    tgt = find_account(to) if to else None
    tgt_txt = f"'{to}' ({tgt['email']})" if tgt else (to or "<label|auto>")
    label = cur_email or "<label>"
    print(f"""
=== ACCOUNT SWITCH GUIDE — Claude Desktop ===
Currently logged in: {cur_email or '?'}      Target: {tgt_txt}

⚠️  GOLDEN RULE — WHERE to run:
   • Use an EXTERNAL terminal (Terminal.app) — NEVER the terminal inside the Claude app
     (quitting the app would kill the session running inside it).
   • WRITES (push, ui restore, groups restore) require the Claude app CLOSED.
   • READS (status, pull, backup, groups backup/show) run with the app open.
   • Nothing touches the history (~/.claude/projects/*.jsonl) or tokens — always reversible.

STEP 1 — capture the current account's state (app may be open)
   python3 switch.py pull
   python3 switch.py backup
   python3 groups.py backup --label {label}

STEP 2 — switch accounts IN THE APP (manual — that's you)
   Quit the app (⌘Q) → log into the target → open the app once (creates the new account's folder) → quit.

STEP 3 — migrate 1 session as a TEST (app CLOSED)
   python3 switch.py test-one <sessionId> --to {to or 'auto'}
   Open the app on the new account, confirm the session shows up and resumes, then quit the app.

STEP 4 — migrate ALL (app CLOSED)
   python3 switch.py push --to {to or 'auto'} --quit --relaunch

STEP 5 — groups (if the grouping disappears after login; app CLOSED)
   python3 groups.py restore {label}   → relaunch the app.

GO BACK (B→A): pull on the new account → log into the old one → push --to <old>. State comes over up to date.
Safety net: `switch.py resume-sheet` generates `claude -r <id>` per session (lossless).
""")


# ---------------------------------------------------------------- [cli]
def main():
    ap = argparse.ArgumentParser(prog="switch.py", description="Reversible CCD account session migrator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("backup")
    sub.add_parser("doctor")
    p_pull = sub.add_parser("pull"); p_pull.add_argument("--from", dest="from_", default="all")
    p_push = sub.add_parser("push")
    p_push.add_argument("--to", default="auto")
    p_push.add_argument("--only", default=None)
    p_push.add_argument("--dry-run", action="store_true")
    p_push.add_argument("--quit", dest="do_quit", action="store_true")
    p_push.add_argument("--relaunch", action="store_true")
    p_push.add_argument("--yes", action="store_true")
    p_rs = sub.add_parser("resume-sheet"); p_rs.add_argument("--out", default=None)
    p_ui = sub.add_parser("ui")
    p_ui.add_argument("action", choices=["capture", "restore"])
    p_ui.add_argument("--label", default="good")
    p_rp = sub.add_parser("report"); p_rp.add_argument("--out", default=None)
    p_ac = sub.add_parser("accounts")
    p_ac.add_argument("action", choices=["list", "register", "remove"])
    p_ac.add_argument("label", nargs="?")
    p_ac.add_argument("--email", default=None)
    p_gd = sub.add_parser("guide"); p_gd.add_argument("--to", default=None)
    p_t1 = sub.add_parser("test-one")
    p_t1.add_argument("session_id")
    p_t1.add_argument("--to", default="auto")
    p_t1.add_argument("--quit", dest="do_quit", action="store_true")
    p_t1.add_argument("--relaunch", action="store_true")
    a = ap.parse_args()

    if a.cmd == "status": status()
    elif a.cmd == "backup": backup()
    elif a.cmd == "doctor": doctor()
    elif a.cmd == "pull": pull(a.from_)
    elif a.cmd == "push":
        push(a.to, a.dry_run, a.only, a.do_quit, a.relaunch, a.yes)
    elif a.cmd == "resume-sheet": resume_sheet(a.out)
    elif a.cmd == "ui":
        (ui_capture if a.action == "capture" else ui_restore)(a.label)
    elif a.cmd == "report": report(a.out)
    elif a.cmd == "accounts": cmd_accounts(a.action, a.label, a.email)
    elif a.cmd == "guide": cmd_guide(a.to)
    elif a.cmd == "test-one":
        pull()  # make sure master has it
        push(a.to, dry_run=False, only=a.session_id, do_quit=a.do_quit, relaunch=a.relaunch, yes=True)


if __name__ == "__main__":
    main()
