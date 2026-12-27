#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
REMOVE_ALL=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"
BIN_LINK="$HOME/.local/bin/gemini-app-run"
DOCK_LINK="$HOME/.local/bin/geminidock"
PLIST_LABEL="com.gemini-app.mcp-gateway"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"

usage() {
  cat <<'EOF'
Usage: bash uninstall.sh [OPTIONS]

Uninstall the GeminiDock main program, the CLI symlinks, and the optional desktop-commander LaunchAgent.

Options:
  --dry-run   Print what would be deleted without deleting anything
  --all       Also clean the gemini-app MCP and Skill config in Antigravity / Codex / Claude Code / Cursor
  -h, --help  Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --all) REMOVE_ALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

echo "=== Uninstalling GeminiDock ==="

# Safety guard before deletion: reject empty paths, non-absolute paths, the root directory, HOME and its parents, and directories without a marker.
# Usage: guard_deletable_dir <target-dir> <marker-file>...
guard_deletable_dir() {
  local target="$1"
  shift
  if [[ -z "$target" ]]; then
    echo "Error: refusing to delete an empty path" >&2
    return 1
  fi
  if [[ "$target" != /* ]]; then
    echo "Error: refusing to delete a non-absolute path: ${target}" >&2
    return 1
  fi
  local resolved
  if ! resolved="$(cd "$target" 2>/dev/null && pwd -P)"; then
    if [[ ! -d "$target" ]]; then
      return 0
    fi
    echo "Error: cannot resolve directory path: ${target}" >&2
    return 1
  fi
  if [[ "$resolved" == "/" ]]; then
    echo "Error: refusing to delete the root directory /" >&2
    return 1
  fi
  local home_resolved
  home_resolved="$(cd "$HOME" 2>/dev/null && pwd -P || printf '%s' "$HOME")"
  if [[ "$resolved" == "$home_resolved" || "$home_resolved" == "$resolved/"* ]]; then
    echo "Error: refusing to delete the HOME directory or its parent: ${target}" >&2
    return 1
  fi
  local marker
  for marker in "$@"; do
    if [[ -f "$resolved/${marker}" ]]; then
      return 0
    fi
  done
  echo "Error: directory has no expected marker file; refusing to delete: ${target}" >&2
  return 1
}

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] would stop and delete LaunchAgent: $PLIST_PATH"
  echo "[dry-run] would delete symlinks: $DOCK_LINK and $BIN_LINK"
  echo "[dry-run] would delete directory: $INSTALL_DIR"
  if [[ "$REMOVE_ALL" -eq 1 ]]; then
    echo "[dry-run] would clean ~/.agents/skills/gemini-app, ~/.codex/skills/gemini-app, ~/.claude/skills/gemini-app, and the colab-gpu Skill"
    echo "[dry-run] would remove the gemini-app and colab-mcp entries from ~/.gemini/config/mcp_config.json, ~/.codex/config.toml, and ~/.cursor/mcp.json"
  fi
  exit 0
fi

launchctl bootout "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
rm -f "$PLIST_PATH"
rm -f "$BIN_LINK" "$DOCK_LINK"
if [[ -L "$HOME/.local/bin/colab" ]]; then
  COLAB_TARGET="$(readlink "$HOME/.local/bin/colab" || true)"
  if [[ "$COLAB_TARGET" == "$INSTALL_DIR/colab-mcp/"* ]]; then
    rm -f "$HOME/.local/bin/colab"
  fi
fi
if ! guard_deletable_dir "$INSTALL_DIR" "gemini-app-run"; then
  exit 1
fi
rm -rf "$INSTALL_DIR"
echo "✓ Deleted the main program and symlinks"

if [[ "$REMOVE_ALL" -eq 1 ]]; then
  resolve_python3() {
    for p in "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "$(command -v python3 2>/dev/null || true)" "/usr/bin/python3"; do
      if [[ -n "$p" && -x "$p" ]] && "${p}" --version >/dev/null 2>&1; then
        echo "$p"
        return 0
      fi
    done
    return 1
  }
  PYTHON_BIN="$(resolve_python3 || true)"
  for skill_dir in \
    "$HOME/.agents/skills/gemini-app" "$HOME/.codex/skills/gemini-app" "$HOME/.claude/skills/gemini-app" \
    "$HOME/.agents/skills/colab-gpu" "$HOME/.codex/skills/colab-gpu" "$HOME/.claude/skills/colab-gpu"; do
    if guard_deletable_dir "$skill_dir" "SKILL.md"; then
      rm -rf "$skill_dir"
    fi
  done
  for jf in "$HOME/.gemini/config/mcp_config.json" "$HOME/.cursor/mcp.json"; do
    if [[ -f "$jf" && -n "$PYTHON_BIN" ]]; then
      "$PYTHON_BIN" - "$jf" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
try:
    d = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
changed = False
for k in ("gemini-app", "desktop-commander", "colab-mcp"):
    if isinstance(d, dict) and isinstance(d.get("mcpServers"), dict) and k in d["mcpServers"]:
        del d["mcpServers"][k]
        changed = True
if changed:
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
    fi
  done
  if [[ -f "$HOME/.codex/config.toml" && -n "$PYTHON_BIN" ]]; then
    "$PYTHON_BIN" - "$HOME/.codex/config.toml" <<'PY'
import re, sys
from pathlib import Path
p = Path(sys.argv[1])
t = p.read_text(encoding="utf-8")
nt = re.sub(r"(?ms)\n?\[mcp_servers\.gemini-app\]\s*\n.*?(?=^\[|\Z)", "", t)
nt = re.sub(r"(?ms)\n?\[mcp_servers\.colab-mcp\]\s*\n.*?(?=^\[|\Z)", "", nt)
if nt != t:
    p.write_text(nt.rstrip() + "\n", encoding="utf-8")
PY
  fi
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove gemini-app >/dev/null 2>&1 || true
    claude mcp remove colab-mcp >/dev/null 2>&1 || true
  fi
  echo "✓ Cleaned the gemini-app / colab-mcp Skill and MCP config from each host Agent"
else
  echo "Note: to also clean each host Agent's MCP / Skill config, pass --all."
fi
