---
name: account-switch
description: >
  Reversible switch of the logged-in Anthropic account in the Claude Desktop app (CCD) on the
  same Mac, WITHOUT losing sessions, history, or the Code-tab grouping. For people with SEVERAL
  accounts: register each account under a nickname and switch by name, with a step-by-step guide
  of WHERE to run each command (external Terminal, app open/closed) so nothing gets corrupted.
  Use whenever the user mentions: switching/alternating the logged-in account in Claude Desktop,
  migrating sessions between accounts, having several Anthropic accounts on the same Mac, not
  losing conversations/groups when logging out/switching, "account switch", going back to a
  previous account with the updated state, registering accounts for switching, inventorying the
  app's sessions, or making a backup before logging out. NOT for claude.ai web nor for
  cloud/remote sessions.
---

# account-switch — reversible account switch in Claude Desktop

Migrates sessions (and optionally groups) between Anthropic accounts on the **same Mac**,
**reversibly and without losing history**. Built for people who have **several accounts** and
alternate between them.

## ⚠️ Golden rule — WHERE to run (read this first)
The two mistakes that corrupt data or drop your session:
1. **Always run from an EXTERNAL Terminal** (Terminal.app / iTerm), **never from the terminal
   inside the Claude Desktop app** — quitting the app would kill that session mid-migration.
2. **Writes require the Claude app CLOSED** (`push`, `ui restore`, `groups restore`). Electron
   rewrites the database on exit and would corrupt/overwrite the copy. **Reads** (`status`, `pull`,
   `backup`, `groups backup/show`, `guide`, `accounts list`) are fine with the app open.

Nothing in this skill touches the **history** (`~/.claude/projects/*.jsonl`) or **tokens** — which
is why it's always reversible. When in doubt, run `python3 scripts/switch.py guide --to <nickname>`
and follow it.

## Why this is needed
The app stores sessions at `~/Library/Application Support/Claude/claude-code-sessions/<accountUuid>/<orgUuid>/local_*.json`
— **scoped to the logged-in account**. Switching accounts makes the app look at a new, empty
folder → the sessions **disappear from the list**. But each `.json` is just light metadata with a
`cliSessionId` pointing to the real transcript at `~/.claude/projects/<cwd>/<cliSessionId>.jsonl`,
which is **per-macOS-user, shared across accounts**. So "bringing" the sessions over =
**mirroring the metadata** into the target account's folder. The history is already there, intact.

| Layer | Where | Scope | This skill |
|---|---|---|---|
| Session metadata | `claude-code-sessions/<acct>/<org>/local_*.json` | per account | **mirrors** (copies, backup-first) |
| Conversation history | `~/.claude/projects/<cwd>/<cliSessionId>.jsonl` | filesystem | **never touches** |
| Code-tab grouping | `Local Storage` → `dframe-store.state` | per account (local) | **backup/restore** optional |
| Canonical master | `~/.claude/account-switch/master/` | account-agnostic | union, newest-wins |

> **State location.** All state (registry, master, backups, groups, UI snapshots) lives under
> `~/.claude/account-switch/` by default — **outside** this skill repo. Override the location by
> exporting `ACCOUNT_SWITCH_HOME=/some/path` before running any command.

## Step 0 — register your accounts (once per account)
Registering lets you switch by **nickname** (`--to work`) instead of a UUID. While logged into each
account (in the app or CLI), run:
```
python3 scripts/switch.py accounts register <nickname>    # captures the currently logged-in account
python3 scripts/switch.py accounts list                   # show registered + detected on disk
```
The registry is stored at `~/.claude/account-switch/accounts.json` (outside the repo — not committed
to git; the shipped `.gitignore` protects it).

## Switch flow (guided)
**Ask for the exact runbook at any time:**
```
python3 scripts/switch.py guide --to <nickname>   # prints the step-by-step with WHERE to run
```
Summary of what it instructs:
1. **(app may be open)** capture the current state:
   `switch.py pull` · `switch.py backup` · `groups.py backup --label <nickname>`
2. **Switch account in the app** (manual): quit the app → log into the target → open once (creates
   the new account's folder) → quit.
3. **(app CLOSED) test 1 session:** `switch.py test-one <sessionId> --to <nickname>` → confirm in the
   GUI that it shows up and resumes → quit the app.
4. **(app CLOSED) migrate all:** `switch.py push --to <nickname> --quit --relaunch`
5. **(app CLOSED) groups, if they disappear:** `groups.py restore <nickname>` → relaunch.
6. **Go back:** `pull` on the new account → log into the old one → `push --to <old>`. State comes over
   up to date (the history is the same shared file; only the metadata travels).

`--to auto` = the real account with the most recent mtime (the just-logged-in one) when you don't
pass a nickname.

## Commands
**`scripts/switch.py`** (sessions + registry + guide)
```
guide --to <nickname>                     # step-by-step runbook (WHERE to run / app open|closed)
accounts list | register <nickname> | remove <nickname>
status                                    # accounts, logged-in account, counts, master
pull [--from all|auto|<acct>]             # capture live sessions -> master
push --to <nickname|auto|acct[/org]> [--dry-run] [--only <sid>] [--quit] [--relaunch]
test-one <sessionId> --to <nickname>      # migrate 1 session (confidence gate)
backup                                    # .tgz snapshot of the stores
ui capture|restore [--label <n>]         # snapshot/restore of Local Storage (layout)
resume-sheet                              # safety net: `cd <cwd> && claude -r <cliSessionId>`
report                                    # HTML inventory (opens in the browser)
doctor                                    # sanity: transcripts present, counts
```
**`scripts/groups.py`** (Code-tab grouping — writes into `dframe-store.state`, app CLOSED)
```
show                                      # groups + current assignment count
backup --label <nickname>                 # save groups -> ~/.claude/account-switch/groups/
restore <label|file.json> [--with-defs] [--dry-run]   # re-inject assignments into the SAME account (app CLOSED)
migrate <label|file.json> [--dry-run]     # CROSS-account: re-maps assignments by NAME (create the defs in the UI first)
```
**`scripts/decode_groups.py`** — forensic reader for Chromium LevelDB (SSTable + snappy), used by `groups.py`.

## Guarantees and safety
- **Two layers.** (1) Metadata migration = best UX (validated: the app lists and resumes).
  (2) `resume-sheet` = `claude -r "<cliSessionId>"` per session, **lossless and guaranteed** even if
  the GUI ignores the copy. You're never stuck.
- **Non-destructive:** `push` only adds/updates in the target leaf and makes a `.tgz` backup first;
  it never deletes the target account's own sessions and never edits transcripts. `groups restore`
  merges (never wipes) and is backup-first.
- **App closed on writes:** the commands refuse to run with the app open (guard via osascript).
- **No secrets:** only session/grouping metadata moves; OAuth tokens (`config.json`) are never
  touched. Registry and master live under `~/.claude/account-switch/` (or `$ACCOUNT_SWITCH_HOME`).

## Honest caveats
- **Groups: DEFINITIONS are server-side, ASSIGNMENTS are local.** They live in `dframe-store.state`
  (not at the top of the JSON). On launch the app reconciles `state.customGroups` with the
  **server**: a definition injected from a file gets **pruned** — it only survives if created in the
  **UI** (which POSTs it to the server). Meanwhile `state.customGroupAssignments`
  (`code:local_<sessionId>`→`cg-<group>`) are **local and injectable** (WAL WriteBatch, CRC32C,
  seq>max, app CLOSED) — BUT the app **prunes any assignment whose target group doesn't exist on
  the server**.
  - **Migrate groups across accounts:** (1) create the definitions in the **target account's UI**
    (fresh uuids); (2) `groups.py migrate <source-snapshot>` re-maps the assignments **by NAME** and
    injects them; (3) relaunch.
  - `code:session_<bridgeId>` keys (bridge / Remote Control sessions) use an ephemeral id and **do
    not migrate** — recreate them by hand. The local `dframe-store` is often EMPTY (the app renders
    from the server); the reader scans every SSTable/WAL layer to find the cg-uuids.
- **Remote connectors re-authenticate per account** (OAuth server-side, not copyable), e.g. Figma,
  Google Drive, any MCP connectors → reconnect on the new account via `/mcp`.
- **Agent-mode** sessions migrate by metadata; the classic `claude -r` targets **foreground** sessions.
- **Archived** sessions have no `.json` in the store (only the transcript) — they don't enter the
  migration by default.

## State / artifacts (`~/.claude/account-switch/`, or `$ACCOUNT_SWITCH_HOME`)
`accounts.json` (registry) · `master/` (index) · `backups/*.tgz` · `groups/*.json` ·
`ui-state/` (layout snapshots) · `inventory.html` · `resume-sheet.md`
