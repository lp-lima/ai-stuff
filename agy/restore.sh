#!/usr/bin/env bash
set -euo pipefail

# Restores Antigravity (AGY) skills, configs, permissions, venvs, and the
# symlinked ebd-google MCP workspace copy from the ai-stuff backup repo.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGY_DIR="$SCRIPT_DIR"
GEMINI_DIR="$HOME/.gemini"
MCP_REPO="/mnt/c/Users/lplim/repos/ebd-google-mcp"
EBD_VENV="$GEMINI_DIR/venvs/ebd-google"
NUBANK_VENV="$GEMINI_DIR/skills/import-nubank-expenses/venv"
PKGS=(google-auth google-auth-oauthlib gspread pillow requests)

echo "[1/5] Restoring skills and config into $GEMINI_DIR..."
mkdir -p "$GEMINI_DIR/skills" "$GEMINI_DIR/config" "$GEMINI_DIR/antigravity-cli"
rsync -a "$AGY_DIR/skills/" "$GEMINI_DIR/skills/"
rsync -a "$AGY_DIR/config/" "$GEMINI_DIR/config/"

echo "[2/5] Restoring top-level rules, settings, statusline, and keybindings..."
for f in GEMINI.md settings.json trustedFolders.json; do
  if [ -f "$AGY_DIR/$f" ]; then
    cp "$AGY_DIR/$f" "$GEMINI_DIR/$f"
  fi
done
for f in settings.json statusline.sh keybindings.json; do
  if [ -f "$AGY_DIR/antigravity-cli/$f" ]; then
    cp "$AGY_DIR/antigravity-cli/$f" "$GEMINI_DIR/antigravity-cli/$f"
  fi
done
if [ -f "$GEMINI_DIR/antigravity-cli/statusline.sh" ]; then
  chmod +x "$GEMINI_DIR/antigravity-cli/statusline.sh"
fi

echo "[3/5] Setting up workspace copy & symlink for ebd-google MCP..."
mkdir -p "$MCP_REPO"
rsync -a --exclude '__pycache__' --exclude '*.pyc' \
  "$AGY_DIR/config/mcp_servers/ebd_google/" "$MCP_REPO/"
mkdir -p "$GEMINI_DIR/config/mcp_servers/ebd_google"
ln -sfn "$MCP_REPO/server.py" "$GEMINI_DIR/config/mcp_servers/ebd_google/server.py"

echo "[4/5] Installing Python libraries on system python3 and dedicated venvs..."
python3 -m pip install --break-system-packages --upgrade "${PKGS[@]}"

mkdir -p "$(dirname "$EBD_VENV")"
python3 -m venv "$EBD_VENV"
"$EBD_VENV/bin/pip" install --upgrade pip "${PKGS[@]}"

if [ -d "$GEMINI_DIR/skills/import-nubank-expenses" ]; then
  python3 -m venv "$NUBANK_VENV"
  "$NUBANK_VENV/bin/pip" install --upgrade pip gspread google-auth
fi

echo "[5/5] Verifying symlink..."
ls -la "$GEMINI_DIR/config/mcp_servers/ebd_google/server.py"

cat <<'EOF'

Restore complete! Manual steps remaining on a fresh machine:
  1. Place your GCP service account key at:
     ~/.gemini/skills/import-nubank-expenses/assets/credentials.json
  2. Sign in to Antigravity (`agy`) and authenticate remote MCPs (Canva, Notion).
EOF
