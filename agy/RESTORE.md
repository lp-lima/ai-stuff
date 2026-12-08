# Recreating the Antigravity (AGY) setup from this backup

This folder (`ai-stuff/agy/`) is a backup of `~/.gemini/`, produced by the `/sync-backup-configs` skill (`~/.gemini/skills/sync-backup-configs/sync.sh`). Restoring on a fresh machine takes one command plus two manual secrets.

## Prerequisites

- WSL (Ubuntu) with `python3` (>= 3.10), `python3-venv`, `rsync`, `git`, and `gpg`.
- Antigravity CLI (`agy`) installed.
- The workspace root is `/mnt/c/Users/lplim`. The repos folder is `/mnt/c/Users/lplim/repos`.

## Quick restore

```bash
git clone git@github.com:lp-lima/ai-stuff.git /mnt/c/Users/lplim/repos/ai-stuff
bash /mnt/c/Users/lplim/repos/ai-stuff/agy/restore.sh
```

Then do the manual steps below and restart `agy`.

## What `restore.sh` does

1. Restores `skills/` and `config/` into `~/.gemini/`.
2. Restores the top-level rules and settings:
   - `GEMINI.md`, `settings.json`, `trustedFolders.json` into `~/.gemini/`.
   - `settings.json`, `statusline.sh`, `keybindings.json` into `~/.gemini/antigravity-cli/`.
3. Recreates the `ebd-google` MCP workspace copy and symlink (see below).
4. Installs the Python libraries on system `python3`, then recreates the venvs:
   - `~/.gemini/venvs/ebd-google`
   - `~/.gemini/skills/import-nubank-expenses/venv`
5. Verifies the symlink.

## Where things live

| Piece | Path | Backed up? |
| --- | --- | --- |
| Skills | `~/.gemini/skills/` | Yes (`skills/`) |
| Global rules | `~/.gemini/GEMINI.md`, `~/.gemini/config/AGENTS.md` | Yes |
| Permissions and mode | `~/.gemini/antigravity-cli/settings.json` | Yes |
| MCP registration | `~/.gemini/config/mcp_config.json` | Yes (`config/`) |
| Hooks | `~/.gemini/config/hooks.json` | Yes (`config/`) |
| ebd-google MCP source of truth | `/mnt/c/Users/lplim/repos/ebd-google-mcp/server.py` | Yes, as a real file at `config/mcp_servers/ebd_google/server.py` (`rsync -aL` follows the symlink) |
| ebd-google live symlink | `~/.gemini/config/mcp_servers/ebd_google/server.py` | No, recreated by `restore.sh` |
| ebd-google venv | `~/.gemini/venvs/ebd-google/` | No, recreated by `restore.sh` |
| nubank venv | `~/.gemini/skills/import-nubank-expenses/venv/` | No, recreated by `restore.sh` |
| GCP service account key | `~/.gemini/skills/import-nubank-expenses/assets/credentials.json` | **No, excluded on purpose** |
| Course registry | `/mnt/c/Users/lplim/repos/revisao_ebd/cursos_registrados.json` | No, lives in its own repo |

## Why the MCP is symlinked

`~/.gemini/config/` is protected by a hardcoded AGY boundary, so agents cannot read or edit files there. The real `server.py` therefore lives in the workspace at `/mnt/c/Users/lplim/repos/ebd-google-mcp/`, where agents can edit it freely. The live path is a symlink to it. Changes take effect when the MCP reloads (restart `agy` or run `/mcp`).

`mcp_config.json` launches the server with `~/.gemini/venvs/ebd-google/bin/python3`, so the MCP does not depend on the Nubank venv.

## Manual steps after `restore.sh`

1. Put the GCP service account key at `~/.gemini/skills/import-nubank-expenses/assets/credentials.json`. It is never committed.
2. Run `agy` and sign in. Re-authenticate the remote MCPs (Canva, Notion) when prompted.
3. Make sure your GPG key is unlocked before any signed commit (`sync.sh` checks this for you).
4. Restart `agy` so permissions, hooks, MCPs and skills reload.

## Permission model in this setup

- `agentMode: accept-edits`, `enableTerminalSandbox: true`, `toolPermission: proceed-in-sandbox`.
- Allow rules cover `~/.gemini/skills`, AGY docs, `curl`, Canva, Notion and ebd-google MCPs, and a few scoped Python scripts.
- Ask rules cover `git push` and `rm`. Deny rules cover `sudo`, `rm -rf /`, `.env` and `.git/`.
- The two hooks in `hooks.json` are disabled. The old wildcard hook allowed everything, and the second one blocked every non-conversation command.

## Backing up again

Run `/sync-backup-configs`. It commits a signed commit and pushes to `origin/main`.
