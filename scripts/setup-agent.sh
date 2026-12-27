#!/usr/bin/env bash
set -euo pipefail

AGENT=""
DRY_RUN=0
NO_AGENTS_MD=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"

usage() {
  cat <<'EOF'
Usage: bash scripts/setup-agent.sh --agent <target> [OPTIONS]

Idempotently connect GeminiDock's MCP service, Skill, and rules snippet into a host AI Agent (auto-backup .bak before changes).

Targets (--agent):
  antigravity   Connect Antigravity (~/.gemini/config/mcp_config.json + ~/.agents/skills/gemini-app)
  codex         Connect Codex CLI / ChatGPT desktop (~/.codex/config.toml + ~/.codex/skills/gemini-app + AGENTS.md)
  claude        Connect Claude Code (~/.claude/skills/gemini-app + claude mcp add)
  cursor        Connect Cursor (~/.cursor/mcp.json)
  all           Auto-detect installed hosts and connect all of them at once

Options:
  --dry-run        Print the files and content that would change without writing to disk
  --no-agents-md   Do not append the rules snippet to ~/.codex/AGENTS.md when configuring codex
  --prefix <dir>   Set the GeminiDock install directory (default ~/.local/share/geminidock)
  -h, --help       Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agent)
      if [[ $# -lt 2 ]]; then echo "Error: --agent requires a target" >&2; exit 2; fi
      AGENT="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-agents-md) NO_AGENTS_MD=1; shift ;;
    --prefix)
      if [[ $# -lt 2 ]]; then echo "Error: --prefix requires a directory" >&2; exit 2; fi
      INSTALL_DIR="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1 (use --help for usage)" >&2; exit 2 ;;
  esac
done

if [[ -z "$AGENT" ]]; then
  usage >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Prefer mcp_server.py from the install directory; fall back to the repo directory if install.sh has not run
if [[ -f "$INSTALL_DIR/mcp_server.py" ]]; then
  MCP_SERVER_PATH="$INSTALL_DIR/mcp_server.py"
  SKILL_SRC="$INSTALL_DIR/skills/gemini-app"
  SNIPPET_SRC="$INSTALL_DIR/AGENTS-snippet.md"
else
  MCP_SERVER_PATH="$REPO_DIR/mcp_server.py"
  SKILL_SRC="$REPO_DIR/skills/gemini-app"
  SNIPPET_SRC="$REPO_DIR/AGENTS-snippet.md"
fi

# Choose the most suitable absolute python3 path (a GUI app's minimal PATH would not find Homebrew Python)
resolve_python3() {
  for p in "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "$(command -v python3 2>/dev/null || true)" "/usr/bin/python3"; do
    if [[ -n "$p" && -x "$p" ]] && "${p}" --version >/dev/null 2>&1; then
      echo "$p"
      return 0
    fi
  done
  echo "Error: no usable python3 found" >&2
  exit 1
}

PYTHON_BIN="$(resolve_python3)"
MCP_PATH_ENV="$(dirname "${PYTHON_BIN}"):/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

echo "=== Connecting GeminiDock to a host Agent ==="
echo "Python: $PYTHON_BIN"
echo "MCP Server: $MCP_SERVER_PATH"

install_shared_skill() {
  local dest="$HOME/.agents/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would install the Skill to ${dest} (shared by Antigravity and Codex; deliberately not placed in ~/.gemini/config/skills/ to avoid Gemini App recursion)"
    return
  fi
  mkdir -p "$dest"
  cp -R "$SKILL_SRC/." "$dest/"
  echo "✓ Installed generic Skill: $dest/SKILL.md"
}

setup_antigravity() {
  echo ""
  echo "--- Configuring Antigravity ---"
  install_shared_skill
  local cfg="$HOME/.gemini/config/mcp_config.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would merge into $cfg -> mcpServers.gemini-app"
    return
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Error: the config file is not valid JSON; the original was backed up to {cfg_path.with_suffix('.json.bak')}: {exc}")
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ Wrote Antigravity MCP: ${cfg} (restart Antigravity to apply)"
}

setup_codex() {
  echo ""
  echo "--- Configuring Codex (CLI / ChatGPT Desktop) ---"
  install_shared_skill
  local cfg="$HOME/.codex/config.toml"
  local skill_link="$HOME/.codex/skills/gemini-app"
  local agents_md="$HOME/.codex/AGENTS.md"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would create symlink $skill_link -> $HOME/.agents/skills/gemini-app"
    echo "[dry-run] would idempotently write [mcp_servers.gemini-app] to $cfg"
    if [[ "$NO_AGENTS_MD" -eq 0 ]]; then
      echo "[dry-run] would append AGENTS-snippet.md to $agents_md if not already present"
    fi
    return
  fi

  mkdir -p "$HOME/.codex/skills"
  ln -sfn "$HOME/.agents/skills/gemini-app" "$skill_link"
  echo "✓ Created Codex Skill symlink: $skill_link"

  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import re, shutil, sys
from pathlib import Path

cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
block = (
    "[mcp_servers.gemini-app]\n"
    f'command = "{py_bin}"\n'
    f'args = ["{srv_path}"]\n'
    f'env = {{ PATH = "{env_path}" }}\n'
    "tool_timeout_sec = 3600\n"
)

if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".toml.bak"))
    text = cfg_path.read_text(encoding="utf-8")
else:
    text = ""

pattern = re.compile(r"(?ms)^\[mcp_servers\.gemini-app\]\s*\n.*?(?=^\[|\Z)")
if pattern.search(text):
    new_text = pattern.sub(block + "\n", text, count=1)
else:
    sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
    new_text = text + sep + block

cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ Wrote Codex MCP: ${cfg} (restart Codex / ChatGPT desktop to apply)"

  if [[ "$NO_AGENTS_MD" -eq 0 && -f "$SNIPPET_SRC" ]]; then
    if [[ -f "$agents_md" ]] && grep -Fq "使用 Gemini App 当子代理" "$agents_md"; then
      echo "✓ $agents_md already contains the Gemini App sub-agent rules (skipping duplicate append)"
    else
      if [[ -f "$agents_md" ]]; then
        cp -p "$agents_md" "${agents_md}.bak"
        printf '\n\n' >> "$agents_md"
      fi
      cat "$SNIPPET_SRC" >> "$agents_md"
      echo "✓ Appended the rules snippet to $agents_md"
    fi
  fi
}

setup_claude() {
  echo ""
  echo "--- Configuring Claude Code ---"
  local dest="$HOME/.claude/skills/gemini-app"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would install the Skill to $dest"
    echo "[dry-run] would run: claude mcp add -s user gemini-app -- $PYTHON_BIN $MCP_SERVER_PATH"
    return
  fi
  mkdir -p "$dest"
  cp -R "$SKILL_SRC/." "$dest/"
  echo "✓ Installed Claude Code Skill: $dest/SKILL.md"
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove gemini-app >/dev/null 2>&1 || true
    claude mcp add -s user gemini-app -- "$PYTHON_BIN" "$MCP_SERVER_PATH"
    echo "✓ Registered user-level MCP via the claude CLI: gemini-app"
  else
    echo "Note: claude CLI not found; after installing Claude Code you can run:"
    echo "  claude mcp add -s user gemini-app -- $PYTHON_BIN $MCP_SERVER_PATH"
  fi
}

setup_cursor() {
  echo ""
  echo "--- Configuring Cursor ---"
  local cfg="$HOME/.cursor/mcp.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would merge into $cfg -> mcpServers.gemini-app"
    return
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$MCP_SERVER_PATH" "$MCP_PATH_ENV" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, srv_path, env_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
data = {}
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Error: the config file is not valid JSON; the original was backed up to {cfg_path.with_suffix('.json.bak')}: {exc}")
    if not isinstance(data, dict):
        data = {}
servers = data.setdefault("mcpServers", {})
servers["gemini-app"] = {
    "command": py_bin,
    "args": [srv_path],
    "env": {"PATH": env_path},
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ Wrote Cursor MCP: ${cfg} (restart Cursor to apply)"
}

case "$AGENT" in
  antigravity) setup_antigravity ;;
  codex) setup_codex ;;
  claude) setup_claude ;;
  cursor) setup_cursor ;;
  all)
    FOUND=0
    if [[ -d "/Applications/Antigravity.app" || -d "$HOME/.gemini/config" ]]; then
      setup_antigravity; FOUND=1
    fi
    if [[ -d "$HOME/.codex" ]] || command -v codex >/dev/null 2>&1; then
      setup_codex; FOUND=1
    fi
    if [[ -d "$HOME/.claude" ]] || command -v claude >/dev/null 2>&1; then
      setup_claude; FOUND=1
    fi
    if [[ -d "/Applications/Cursor.app" || -d "$HOME/.cursor" ]]; then
      setup_cursor; FOUND=1
    fi
    if [[ "$FOUND" -eq 0 ]]; then
      echo "No Antigravity / Codex / Claude Code / Cursor detected; specify --agent <target> explicitly." >&2
      exit 1
    fi
    ;;
  *)
    echo "Error: unsupported --agent value '$AGENT' (options: antigravity | codex | claude | cursor | all)" >&2
    exit 2
    ;;
esac

echo ""
echo "=== Connection complete ==="
echo "Note: restart the host app to load the new MCP tools, and make sure it is checked under System Settings -> Privacy & Security -> Accessibility."
