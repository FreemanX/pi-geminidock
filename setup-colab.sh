#!/usr/bin/env bash
set -euo pipefail

AGENT="all"
DRY_RUN=0
UPGRADE=0
UNINSTALL=0
INSTALL_UV=0
HEADLESS_ONLY=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"
COLAB_REPO_URL="${GEMINIDOCK_COLAB_MCP_REPO:-git+https://github.com/googlecolab/colab-mcp}"
COLAB_CLI_PKG="${GEMINIDOCK_COLAB_CLI_PKG:-google-colab-cli}"

usage() {
  cat <<'EOF'
Usage: bash setup-colab.sh [OPTIONS]

Install and connect the optional Google Colab GPU compute extension (dual mode):
  1. Headless GPU mode (recommended default): built on the official googlecolab/google-colab-cli; after one terminal login writes to the system keychain,
     request CPU/GPU/TPU fully in the background (T4/L4/G4/A100/H100/TPU v5e1/v6e1) without opening a browser.
  2. Browser Notebook mode (optional): built on the official googlecolab/colab-mcp, supports visual editing of web .ipynb files.

Options:
  --agent <target>   Host Agent to connect (default all, auto-detects installed hosts)
                     options: antigravity | codex | claude | cursor | all | none
  --prefix <dir>     Set the GeminiDock install directory (default ~/.local/share/geminidock)
  --headless-only    Install only the headless google-colab-cli, not the browser colab-mcp
  --upgrade          Re-fetch and upgrade the official google-colab-cli and colab-mcp
  --install-uv       Run the official script to install uv if it is missing
  --dry-run          Dry run: print the actions without writing to disk
  --uninstall        Remove the local Colab runtime, symlinks, and the colab-mcp config and Skill from each host
  -h, --help         Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --agent)
      if [[ $# -lt 2 ]]; then echo "Error: --agent requires a target" >&2; exit 2; fi
      AGENT="$2"; shift 2 ;;
    --prefix)
      if [[ $# -lt 2 ]]; then echo "Error: --prefix requires a directory" >&2; exit 2; fi
      INSTALL_DIR="$2"; shift 2 ;;
    --headless-only) HEADLESS_ONLY=1; shift ;;
    --upgrade) UPGRADE=1; shift ;;
    --install-uv) INSTALL_UV=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1 (use --help for usage)" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COLAB_DIR="$INSTALL_DIR/colab-mcp"
VENV_DIR="$COLAB_DIR/.venv"
CLI_VENV_DIR="$COLAB_DIR/.cli-venv"
COLAB_BIN="$VENV_DIR/bin/colab-mcp"
CLI_BIN="$CLI_VENV_DIR/bin/colab"
CLI_LINK="$HOME/.local/bin/colab"
BRIDGE_SRC="$SCRIPT_DIR/colab_mcp_bridge.py"
BRIDGE_DST="$INSTALL_DIR/colab_mcp_bridge.py"
SKILL_SRC="$SCRIPT_DIR/skills/colab-gpu"
if [[ ! -d "$SKILL_SRC" && -d "$INSTALL_DIR/skills/colab-gpu" ]]; then
  SKILL_SRC="$INSTALL_DIR/skills/colab-gpu"
fi
if [[ ! -f "$BRIDGE_SRC" && -f "$BRIDGE_DST" ]]; then
  BRIDGE_SRC="$BRIDGE_DST"
fi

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

resolve_uv() {
  for p in "$HOME/.local/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv" "$HOME/.cargo/bin/uv" "$(command -v uv 2>/dev/null || true)"; do
    if [[ -n "$p" && -x "$p" ]]; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(resolve_python3)"
MCP_PATH_ENV="$(dirname "${PYTHON_BIN}"):/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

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

if [[ "$UNINSTALL" -eq 1 ]]; then
  echo "=== Uninstalling the GeminiDock Colab GPU extension (colab-mcp + google-colab-cli) ==="
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would delete directory: $COLAB_DIR"
    echo "[dry-run] would delete the bridge script: $BRIDGE_DST"
    echo "[dry-run] would also remove $CLI_LINK if it points into $COLAB_DIR"
    echo "[dry-run] would clean ~/.agents/skills/colab-gpu, ~/.codex/skills/colab-gpu, ~/.claude/skills/colab-gpu"
    echo "[dry-run] would remove the colab-mcp config from Antigravity / Codex / Claude Code / Cursor"
    exit 0
  fi

  if [[ -L "$CLI_LINK" ]]; then
    LINK_TARGET="$(readlink "$CLI_LINK" || true)"
    if [[ "$LINK_TARGET" == "$COLAB_DIR/"* ]]; then
      rm -f "$CLI_LINK"
    fi
  fi
  if ! guard_deletable_dir "$COLAB_DIR" "run-colab-mcp.sh"; then
    exit 1
  fi
  rm -rf "$COLAB_DIR"
  rm -f "$BRIDGE_DST"
  for skill_dir in \
    "$HOME/.agents/skills/colab-gpu" "$HOME/.codex/skills/colab-gpu" "$HOME/.claude/skills/colab-gpu"; do
    if guard_deletable_dir "$skill_dir" "SKILL.md"; then
      rm -rf "$skill_dir"
    fi
  done

  for jf in "$HOME/.gemini/config/mcp_config.json" "$HOME/.cursor/mcp.json"; do
    if [[ -f "$jf" ]]; then
      "$PYTHON_BIN" - "$jf" <<'PY'
import json, shutil, sys
from pathlib import Path
p = Path(sys.argv[1])
try:
    d = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
if isinstance(d, dict) and isinstance(d.get("mcpServers"), dict) and "colab-mcp" in d["mcpServers"]:
    shutil.copy2(p, p.with_suffix(".json.bak"))
    del d["mcpServers"]["colab-mcp"]
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
    fi
  done

  if [[ -f "$HOME/.codex/config.toml" ]]; then
    "$PYTHON_BIN" - "$HOME/.codex/config.toml" <<'PY'
import re, shutil, sys
from pathlib import Path
p = Path(sys.argv[1])
t = p.read_text(encoding="utf-8")
nt = re.sub(r"(?ms)\n?\[mcp_servers\.colab-mcp\]\s*\n.*?(?=^\[|\Z)", "", t)
if nt != t:
    shutil.copy2(p, p.with_suffix(".toml.bak"))
    p.write_text(nt.rstrip() + "\n", encoding="utf-8")
PY
  fi

  if command -v claude >/dev/null 2>&1; then
    claude mcp remove colab-mcp >/dev/null 2>&1 || true
  fi

  echo "✓ Colab GPU extension uninstalled and cleaned"
  exit 0
fi

echo "=== Installing the GeminiDock Colab GPU extension (headless google-colab-cli + browser colab-mcp) ==="
echo "Install directory: $COLAB_DIR"
echo "Host Python: $PYTHON_BIN"

UV_BIN=""
if UV_BIN="$(resolve_uv)"; then
  echo "✓ Detected uv: $UV_BIN ($("$UV_BIN" --version 2>/dev/null || echo 'unknown'))"
else
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] uv not found (a real install needs uv first, or pass --install-uv)"
  elif [[ "$INSTALL_UV" -eq 1 ]]; then
    echo "uv not found; installing uv via the official script..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    UV_BIN="$(resolve_uv || true)"
    if [[ -z "$UV_BIN" ]]; then
      echo "Error: no executable found after installing uv; check PATH and retry." >&2
      exit 1
    fi
    echo "✓ uv installed: $UV_BIN"
  else
    echo "Error: uv not found (the official google-colab-cli and colab-mcp need uv to manage an isolated Python 3.13 runtime)." >&2
    echo "Install uv first (any of these), or rerun this script with --install-uv:" >&2
    echo "  brew install uv" >&2
    echo "  # or the official script:" >&2
    echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
  fi
fi

if [[ ! -f "$BRIDGE_SRC" ]]; then
  echo "Error: bridge script not found: $BRIDGE_SRC" >&2
  exit 1
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] would create an isolated Python 3.13 venv at $CLI_VENV_DIR and install the headless CLI: $COLAB_CLI_PKG"
  echo "[dry-run] would create command symlink: $CLI_LINK -> $CLI_BIN"
  if [[ "$HEADLESS_ONLY" -eq 0 ]]; then
    echo "[dry-run] would create an isolated Python 3.13 venv at $VENV_DIR and install the browser version: $COLAB_REPO_URL"
  else
    echo "[dry-run] --headless-only is set; skipping the browser colab-mcp install"
  fi
  echo "[dry-run] would copy the bridge script to: $BRIDGE_DST"
  echo "[dry-run] would generate wrapper script: $COLAB_DIR/run-colab-mcp.sh"
  echo "[dry-run] would test the colab_mcp_bridge.py stdio MCP handshake and headless CLI check"
else
  mkdir -p "$INSTALL_DIR" "$COLAB_DIR" "$HOME/.local/bin"
  if [[ "$BRIDGE_SRC" != "$BRIDGE_DST" ]]; then
    cp -f "$BRIDGE_SRC" "$BRIDGE_DST"
  fi
  chmod +x "$BRIDGE_DST"

  # 1. Install the official headless google-colab-cli (separate .cli-venv, fully isolated from colab-mcp dependencies)
  if [[ "$UPGRADE" -eq 1 || ! -x "$CLI_BIN" ]]; then
    echo "Installing the official headless google-colab-cli into an isolated environment ($CLI_VENV_DIR)..."
    if [[ ! -x "$CLI_VENV_DIR/bin/python" ]]; then
      "$UV_BIN" venv --python 3.13 "$CLI_VENV_DIR"
    fi
    if [[ "$UPGRADE" -eq 1 ]]; then
      "$UV_BIN" pip install --python "$CLI_VENV_DIR/bin/python" --upgrade "$COLAB_CLI_PKG"
    else
      "$UV_BIN" pip install --python "$CLI_VENV_DIR/bin/python" "$COLAB_CLI_PKG"
    fi
  else
    echo "✓ Found a local headless google-colab-cli (skipping reinstall; add --upgrade to upgrade): $CLI_BIN"
  fi

  if [[ ! -x "$CLI_BIN" ]]; then
    echo "Error: $CLI_BIN not found after install" >&2
    exit 1
  fi
  ln -sfn "$CLI_BIN" "$CLI_LINK"
  echo "✓ Headless colab CLI ready: $CLI_LINK -> $CLI_BIN ($("$CLI_BIN" version 2>/dev/null || echo 'ok'))"

  # 2. Install the official browser colab-mcp (optional, for interactive .ipynb editing)
  if [[ "$HEADLESS_ONLY" -eq 0 ]]; then
    if [[ "$UPGRADE" -eq 1 || ! -x "$COLAB_BIN" ]]; then
      echo "Installing the official browser googlecolab/colab-mcp into an isolated environment ($VENV_DIR)..."
      if [[ ! -x "$VENV_DIR/bin/python" ]]; then
        "$UV_BIN" venv --python 3.13 "$VENV_DIR"
      fi
      if [[ "$UPGRADE" -eq 1 ]]; then
        "$UV_BIN" pip install --python "$VENV_DIR/bin/python" --upgrade --reinstall-package colab-mcp "$COLAB_REPO_URL"
      else
        "$UV_BIN" pip install --python "$VENV_DIR/bin/python" "$COLAB_REPO_URL"
      fi
    else
      echo "✓ Found a local browser colab-mcp (skipping reinstall; add --upgrade to upgrade): $COLAB_BIN"
    fi
    if [[ ! -x "$COLAB_BIN" ]]; then
      echo "Error: $COLAB_BIN not found after install" >&2
      exit 1
    fi
  fi

  cat > "$COLAB_DIR/run-colab-mcp.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PATH="${MCP_PATH_ENV}:\${PATH:-}"
export GEMINIDOCK_COLAB_CLI_BIN="${CLI_BIN}"
export GEMINIDOCK_COLAB_MCP_BIN="${COLAB_BIN}"
exec "${PYTHON_BIN}" "${BRIDGE_DST}" "\$@"
EOF
  chmod +x "$COLAB_DIR/run-colab-mcp.sh"
  echo "✓ Local Colab dual-mode runtime and bridge script ready"

  echo "Verifying the colab-mcp bridge stdio handshake..."
  VERIFY_OUT="$("$PYTHON_BIN" - "$PYTHON_BIN" "$BRIDGE_DST" "$COLAB_BIN" "$CLI_BIN" "$HEADLESS_ONLY" <<'PY'
import json, os, subprocess, sys

py_bin, bridge_path, colab_bin, cli_bin, headless_only = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5] == "1"
env = os.environ.copy()
env["GEMINIDOCK_COLAB_MCP_BIN"] = colab_bin
env["GEMINIDOCK_COLAB_CLI_BIN"] = cli_bin
p = subprocess.Popen(
    [py_bin, bridge_path],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    env=env,
)
try:
    def rpc(obj):
        p.stdin.write(json.dumps(obj) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "setup-colab", "version": "2.0"}}})
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    p.stdin.flush()
    r2 = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tools = [t["name"] for t in r2["result"]["tools"]]
    r3 = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "colab_headless_status", "arguments": {}}})
    hs = json.loads(r3["result"]["content"][0]["text"])
    if not hs.get("cli_installed"):
        raise RuntimeError(f"headless cli not installed: {hs}")
    if not headless_only:
        r4 = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "colab_status", "arguments": {}}})
        bs = json.loads(r4["result"]["content"][0]["text"])
        if not bs.get("upstream_running"):
            raise RuntimeError(f"browser colab-mcp not running: {bs.get('error')}")
    auth_tag = "signed in" if hs.get("authenticated") else "needs one-time terminal login (colab whoami)"
    print(f"{len(tools)} tools ({','.join(tools[:6])}...) | headless auth: {auth_tag}")
finally:
    p.terminate()
    try:
        p.wait(timeout=3)
    except Exception:
        p.kill()
PY
)"
  echo "✓ stdio MCP handshake passed: ${VERIFY_OUT}"
fi

install_shared_colab_skill() {
  local dest="$HOME/.agents/skills/colab-gpu"
  if [[ ! -d "$SKILL_SRC" ]]; then
    return
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would install the Skill to ${dest}"
    return
  fi
  mkdir -p "$dest"
  cp -R "$SKILL_SRC/." "$dest/"
  echo "✓ Installed generic Skill: $dest/SKILL.md"
}

setup_antigravity() {
  echo ""
  echo "--- Configuring Antigravity (colab-mcp) ---"
  install_shared_colab_skill
  local cfg="$HOME/.gemini/config/mcp_config.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would merge into $cfg -> mcpServers.colab-mcp"
    return
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$BRIDGE_DST" "$MCP_PATH_ENV" "$COLAB_BIN" "$CLI_BIN" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, bridge_path, env_path, colab_bin, cli_bin = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6]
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
servers["colab-mcp"] = {
    "command": py_bin,
    "args": [bridge_path],
    "env": {
        "PATH": env_path,
        "GEMINIDOCK_COLAB_CLI_BIN": cli_bin,
        "GEMINIDOCK_COLAB_MCP_BIN": colab_bin,
    },
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
  echo "✓ Wrote Antigravity MCP: ${cfg} (restart Antigravity to apply)"
}

setup_codex() {
  echo ""
  echo "--- Configuring Codex (CLI / ChatGPT Desktop) (colab-mcp) ---"
  install_shared_colab_skill
  local cfg="$HOME/.codex/config.toml"
  local skill_link="$HOME/.codex/skills/colab-gpu"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would create symlink $skill_link -> $HOME/.agents/skills/colab-gpu"
    echo "[dry-run] would idempotently write [mcp_servers.colab-mcp] to $cfg"
    return
  fi
  if [[ -d "$HOME/.agents/skills/colab-gpu" ]]; then
    mkdir -p "$HOME/.codex/skills"
    ln -sfn "$HOME/.agents/skills/colab-gpu" "$skill_link"
    echo "✓ Created Codex Skill symlink: $skill_link"
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$BRIDGE_DST" "$MCP_PATH_ENV" "$COLAB_BIN" "$CLI_BIN" <<'PY'
import re, shutil, sys
from pathlib import Path

cfg_path, py_bin, bridge_path, env_path, colab_bin, cli_bin = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6]
block = (
    "[mcp_servers.colab-mcp]\n"
    f'command = "{py_bin}"\n'
    f'args = ["{bridge_path}"]\n'
    "startup_timeout_sec = 30\n"
    "tool_timeout_sec = 900\n"
    f'env = {{ PATH = "{env_path}", GEMINIDOCK_COLAB_CLI_BIN = "{cli_bin}", GEMINIDOCK_COLAB_MCP_BIN = "{colab_bin}" }}\n'
)

if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".toml.bak"))
    text = cfg_path.read_text(encoding="utf-8")
else:
    text = ""

pattern = re.compile(r"(?ms)^\[mcp_servers\.colab-mcp\]\s*\n.*?(?=^\[|\Z)")
if pattern.search(text):
    new_text = pattern.sub(block + "\n", text, count=1)
else:
    sep = "\n\n" if text and not text.endswith("\n\n") else ("\n" if text and not text.endswith("\n") else "")
    new_text = text + sep + block

cfg_path.write_text(new_text, encoding="utf-8")
PY
  echo "✓ Wrote Codex MCP: ${cfg} (restart Codex / ChatGPT desktop to apply)"
}

setup_claude() {
  echo ""
  echo "--- Configuring Claude Code (colab-mcp) ---"
  local dest="$HOME/.claude/skills/colab-gpu"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would install the Skill to $dest"
    echo "[dry-run] would run: claude mcp add -s user colab-mcp -- $COLAB_DIR/run-colab-mcp.sh"
    return
  fi
  if [[ -d "$SKILL_SRC" ]]; then
    mkdir -p "$dest"
    cp -R "$SKILL_SRC/." "$dest/"
    echo "✓ Installed Claude Code Skill: $dest/SKILL.md"
  fi
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove colab-mcp >/dev/null 2>&1 || true
    claude mcp add -s user colab-mcp -- "$COLAB_DIR/run-colab-mcp.sh"
    echo "✓ Registered user-level MCP via the claude CLI: colab-mcp"
  else
    echo "Note: claude CLI not found; after installing Claude Code you can run:"
    echo "  claude mcp add -s user colab-mcp -- $COLAB_DIR/run-colab-mcp.sh"
  fi
}

setup_cursor() {
  echo ""
  echo "--- Configuring Cursor (colab-mcp) ---"
  local cfg="$HOME/.cursor/mcp.json"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would merge into $cfg -> mcpServers.colab-mcp"
    return
  fi
  mkdir -p "$(dirname "$cfg")"
  "$PYTHON_BIN" - "$cfg" "$PYTHON_BIN" "$BRIDGE_DST" "$MCP_PATH_ENV" "$COLAB_BIN" "$CLI_BIN" <<'PY'
import json, shutil, sys
from pathlib import Path
cfg_path, py_bin, bridge_path, env_path, colab_bin, cli_bin = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6]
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
servers["colab-mcp"] = {
    "command": py_bin,
    "args": [bridge_path],
    "env": {
        "PATH": env_path,
        "GEMINIDOCK_COLAB_CLI_BIN": cli_bin,
        "GEMINIDOCK_COLAB_MCP_BIN": colab_bin,
    },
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
  none)
    echo ""
    echo "--agent none set; skipping host MCP writes. Call directly: $COLAB_DIR/run-colab-mcp.sh"
    ;;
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
      echo ""
      echo "No Antigravity / Codex / Claude Code / Cursor detected."
      echo "The local runtime is ready; connect it to any MCP client manually:"
      echo "  command: $COLAB_DIR/run-colab-mcp.sh"
    fi
    ;;
  *)
    echo "Error: unsupported --agent value '${AGENT}' (options: antigravity | codex | claude | cursor | all | none)" >&2
    exit 2
    ;;
esac

echo ""
echo "=== Colab GPU extension configuration complete ==="
echo "Next steps:"
echo "1. For the first headless GPU use, authorize once in a terminal (the token is stored in the macOS keychain, so no browser popup later):"
echo "   colab whoami"
echo "2. Restart the host app (Antigravity / ChatGPT desktop / Cursor) to load the new colab-mcp tools."
echo "3. In the conversation, tell the Agent: \"run nvidia-smi on a headless Colab T4 GPU to test the environment\"."
echo "4. Compliance note: use it only for compute and experiment tasks; run colab stop to release persistent sessions; do not build a public LLM reverse proxy on it."
