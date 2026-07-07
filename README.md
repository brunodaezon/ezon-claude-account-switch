# ezon-claude-account-switch

A Claude Code / Claude Desktop **skill** to reversibly switch the logged-in Anthropic account on
the same Mac — **without losing sessions, history, or the Code-tab grouping**. Built for people who
juggle **several accounts**.

> Repository name: `ezon-claude-account-switch`. The skill itself installs and triggers as
> **`account-switch`** (invoke it as `/account-switch`).

---

## English

### What it is
The Claude Desktop app scopes its session list to the *logged-in account*. Switch accounts and the
list looks empty — but the actual conversation transcripts live on disk, shared across accounts.
This skill **mirrors the light session metadata** into the target account (and back), so every
session stays visible and resumable, reversibly. It never touches your history or your OAuth tokens.

### Install
Copy this repo into your Claude skills directory as `account-switch`:
```bash
git clone https://github.com/<you>/ezon-claude-account-switch.git \
  ~/.claude/skills/account-switch
```
Requirements: macOS, Python 3 (standard library only — **no third-party dependencies**).

### Golden rule (read before using)
- **Run from an EXTERNAL terminal** (Terminal.app / iTerm) — **never** the terminal inside the
  Claude app (quitting the app would kill that session mid-migration).
- **Writes** (`push`, `ui restore`, `groups restore`) require the **Claude app CLOSED**. The
  commands refuse to run otherwise.
- **Reads** (`status`, `pull`, `backup`, `guide`, `accounts list`, `groups show/backup`) are fine
  with the app open.

### Quickstart
```bash
cd ~/.claude/skills/account-switch

# 1) Register each account once, while logged into it (app or CLI):
python3 scripts/switch.py accounts register work
python3 scripts/switch.py accounts list

# 2) Ask for the exact, ordered runbook any time:
python3 scripts/switch.py guide --to work

# 3) Follow it: pull → backup → switch account in the app → test-one → push
```

### Where your data lives
- **History** (never touched): `~/.claude/projects/<cwd>/<cliSessionId>.jsonl`.
- **This skill's state** (registry, master index, backups, group snapshots): `~/.claude/account-switch/`
  by default. Relocate it by exporting `ACCOUNT_SWITCH_HOME=/some/path` before running any command.

### Safety
- Non-destructive: `push` is additive and **backup-first**; it never deletes the target account's
  own sessions and never edits transcripts.
- **No secrets** are moved — only session/grouping metadata. OAuth tokens are never touched.
- Your `accounts.json` (which would contain your real account UUIDs / emails) is **git-ignored** by
  the shipped `.gitignore`, so you can't accidentally commit it. It also lives outside the repo.

---

## Português

### O que é
O app Claude Desktop escopa a lista de sessões pela *conta logada*. Ao trocar de conta a lista fica
vazia — mas os transcripts das conversas ficam no disco, compartilhados entre contas. Esta skill
**espelha o metadado leve das sessões** para a conta-alvo (e de volta), mantendo cada sessão
visível e retomável, de forma reversível. Nunca toca no seu histórico nem nos seus tokens OAuth.

### Instalação
Copie este repo para o diretório de skills do Claude como `account-switch`:
```bash
git clone https://github.com/<voce>/ezon-claude-account-switch.git \
  ~/.claude/skills/account-switch
```
Requisitos: macOS, Python 3 (só biblioteca padrão — **sem dependências de terceiros**).

### Regra de ouro (leia antes de usar)
- **Rode num terminal EXTERNO** (Terminal.app / iTerm) — **nunca** o terminal de dentro do app
  Claude (fechar o app mataria a sessão no meio da migração).
- **Escritas** (`push`, `ui restore`, `groups restore`) exigem o **app Claude FECHADO**. Os
  comandos se recusam a rodar caso contrário.
- **Leituras** (`status`, `pull`, `backup`, `guide`, `accounts list`, `groups show/backup`) rodam
  com o app aberto.

### Início rápido
```bash
cd ~/.claude/skills/account-switch

# 1) Registre cada conta uma vez, logado nela (app ou CLI):
python3 scripts/switch.py accounts register trabalho
python3 scripts/switch.py accounts list

# 2) Peça o roteiro exato, passo a passo, a qualquer momento:
python3 scripts/switch.py guide --to trabalho

# 3) Siga: pull → backup → trocar de conta no app → test-one → push
```

### Onde ficam seus dados
- **Histórico** (nunca tocado): `~/.claude/projects/<cwd>/<cliSessionId>.jsonl`.
- **Estado desta skill** (registro, índice master, backups, snapshots de grupos):
  `~/.claude/account-switch/` por padrão. Realoque exportando `ACCOUNT_SWITCH_HOME=/algum/caminho`
  antes de rodar qualquer comando.

### Segurança
- Não-destrutivo: `push` é aditivo e faz **backup antes**; nunca apaga as sessões próprias da
  conta-alvo e nunca edita transcripts.
- **Nenhum secret** é movido — só metadado de sessão/agrupamento. Tokens OAuth nunca são tocados.
- Seu `accounts.json` (que conteria os UUIDs / e-mails reais das suas contas) é **ignorado pelo
  git** via `.gitignore`, então você não commita por acidente. Ele também vive fora do repo.

---

_See [`SKILL.md`](SKILL.md) for the full reference: architecture, every command, guarantees, and the
honest caveats about server-side group definitions vs. local assignments._
