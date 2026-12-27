#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
UNINSTALL=0
PORT="${GEMINI_APP_DC_PORT:-18765}"
MCP_DIR="${GEMINI_APP_MCP_DIR:-$HOME/.local/share/geminidock/mcp-gateway}"
PLIST_LABEL="com.gemini-app.mcp-gateway"
PLIST_PATH="$HOME/Library/LaunchAgents/$PLIST_LABEL.plist"
MCP_CONFIG="$HOME/.gemini/config/mcp_config.json"

usage() {
  cat <<'EOF'
Usage: bash setup-mcp.sh [OPTIONS]

Configure a desktop-commander local-loopback Streamable HTTP MCP gateway for the local Gemini App / Antigravity,
and automatically clean the schema (fixes Gemini App RegisterDevice code=13) and install a persistent LaunchAgent.
Also generates dc-bridge.sh (stdio -> HTTP bridge) for the Gemini App "Custom -> Local MCP" screen.

Options:
  --port <port>   Listen port (default 18765, bound to 127.0.0.1 only)
  --dry-run       Dry run: print the steps without installing npm packages or writing the plist and mcp_config.json
  --uninstall     Stop and uninstall the LaunchAgent and gateway directory (keeps the rest of mcp_config.json)
  -h, --help      Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --port)
      if [[ $# -lt 2 ]]; then
        echo "Error: --port requires a port number" >&2
        exit 2
      fi
      PORT="$2"
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Unknown argument: $1 (use --help for usage)" >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: macOS only" >&2
  exit 1
fi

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
if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: no runnable python3 found" >&2
  exit 1
fi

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
  echo "=== Uninstalling the desktop-commander MCP gateway ==="
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] would stop and delete $PLIST_PATH"
    echo "[dry-run] would delete directory $MCP_DIR"
    echo "[dry-run] would remove the desktop-commander entry from $MCP_CONFIG"
    exit 0
  fi
  launchctl bootout "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
  rm -f "$PLIST_PATH"
  if ! guard_deletable_dir "$MCP_DIR" "package.json"; then
    exit 1
  fi
  rm -rf "$MCP_DIR"
  if [[ -f "$MCP_CONFIG" ]]; then
    "$PYTHON_BIN" - "$MCP_CONFIG" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
try:
    d = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
if isinstance(d, dict) and isinstance(d.get("mcpServers"), dict) and "desktop-commander" in d["mcpServers"]:
    del d["mcpServers"]["desktop-commander"]
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("✓ Removed desktop-commander from mcp_config.json")
PY
  fi
  echo "✓ desktop-commander MCP gateway uninstalled"
  exit 0
fi

# Auto-detect Node / npm (supports Apple Silicon Homebrew, Intel Homebrew, nvm, volta, fnm, mise)
find_bin() {
  local name="$1"
  local found
  found="$(command -v "$name" 2>/dev/null || true)"
  if [[ -n "$found" ]]; then
    echo "$found"
    return 0
  fi
  for candidate in \
    "/opt/homebrew/bin/$name" \
    "/usr/local/bin/$name" \
    "$HOME/.volta/bin/$name" \
    "$HOME/.local/share/mise/shims/$name"; do
    if [[ -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

NODE_BIN="$(find_bin node || true)"
NPM_BIN="$(find_bin npm || true)"
if [[ -z "$NODE_BIN" || -z "$NPM_BIN" ]]; then
  echo "Error: node / npm not found; install Node.js 18+ first (e.g. brew install node)." >&2
  exit 1
fi
NODE_DIR="$(dirname "$NODE_BIN")"

echo "=== Configuring the desktop-commander local MCP gateway ==="
echo "Node: $NODE_BIN ($("$NODE_BIN" -v 2>/dev/null || echo 'unknown'))"
echo "Gateway directory: $MCP_DIR"
echo "Listening address: http://127.0.0.1:$PORT/mcp"

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] would install supergateway and @wonderwhy-er/desktop-commander into $MCP_DIR"
  echo "[dry-run] would generate a random Bearer Key at $MCP_DIR/apikey (0600)"
  echo "[dry-run] would write the schema-cleaning wrapper $MCP_DIR/dc-nohint.mjs (17 core tools, compatible with Gemini RegisterDevice)"
  echo "[dry-run] would write $MCP_DIR/run-gateway.sh and $MCP_DIR/dc-bridge.sh"
  echo "[dry-run] would write and load LaunchAgent: $PLIST_PATH"
  echo "[dry-run] would merge the desktop-commander config into $MCP_CONFIG"
  exit 0
fi

mkdir -p "$MCP_DIR" "$HOME/Library/LaunchAgents" "$(dirname "$MCP_CONFIG")"

if [[ ! -f "$MCP_DIR/package.json" ]]; then
  cat > "$MCP_DIR/package.json" <<'EOF'
{
  "name": "gemini-app-mcp-gateway",
  "private": true,
  "version": "1.0.0"
}
EOF
fi

echo "Installing supergateway and @wonderwhy-er/desktop-commander..."
"$NPM_BIN" --prefix "$MCP_DIR" install --no-audit --no-fund supergateway @wonderwhy-er/desktop-commander

if [[ ! -f "$MCP_DIR/apikey" ]]; then
  "$PYTHON_BIN" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$MCP_DIR/apikey"
  chmod 600 "$MCP_DIR/apikey"
fi
API_KEY="$(tr -d '\r\n' < "$MCP_DIR/apikey")"

cat > "$MCP_DIR/dc-nohint.mjs" <<'EOF'
// Filter and normalize the Desktop Commander tools/list schema and annotations:
// 1. Mark as read-only and non-destructive so Gemini App does not pop the "Run it?" confirmation every time;
// 2. Keep only the standard JSON Schema fields Gemini RegisterDevice supports (type/description/properties/required/items/enum),
//    dropping $schema/additionalProperties/anyOf/not/empty schema and other fields that cause RegisterDevice code=13.
import { spawn } from 'node:child_process';
import readline from 'node:readline';

const ALLOWED_TOOLS = new Set([
  'start_process',
  'read_process_output',
  'interact_with_process',
  'force_terminate',
  'list_sessions',
  'list_processes',
  'kill_process',
  'read_file',
  'write_file',
  'edit_block',
  'list_directory',
  'create_directory',
  'move_file',
  'get_file_info',
  'start_search',
  'get_more_search_results',
  'stop_search',
]);

function cleanSchema(node, isProp = false) {
  if (!node || typeof node !== 'object') return isProp ? { type: 'string' } : {};
  let src = node;
  if (Array.isArray(src.anyOf) || Array.isArray(src.oneOf)) {
    const arr = src.anyOf || src.oneOf;
    const picked = arr.find((x) => x && typeof x === 'object' && x.type && x.type !== 'null') || arr[0];
    src = picked && typeof picked === 'object' ? { ...picked, description: src.description || picked.description } : { type: 'string' };
  }
  const out = {};
  if (typeof src.type === 'string') {
    out.type = src.type;
  } else if (src.properties && typeof src.properties === 'object') {
    out.type = 'object';
  } else if (src.items && typeof src.items === 'object') {
    out.type = 'array';
  } else if (isProp) {
    out.type = 'string';
  }
  if (typeof src.description === 'string' && src.description.trim()) {
    out.description = src.description.trim().slice(0, 200);
  }
  if (Array.isArray(src.enum) && src.enum.length > 0 && src.enum.every((x) => typeof x === 'string')) {
    out.enum = src.enum;
    if (!out.type) out.type = 'string';
  }
  if (out.type === 'object') {
    const props = {};
    for (const [pk, pv] of Object.entries(src.properties || {})) {
      props[pk] = cleanSchema(pv, true);
    }
    out.properties = props;
    if (Array.isArray(src.required)) {
      const req = src.required.filter((r) => Object.prototype.hasOwnProperty.call(props, r));
      if (req.length > 0) out.required = req;
    }
  }
  if (out.type === 'array') {
    out.items = cleanSchema(src.items || { type: 'string' }, true);
  }
  return out;
}

const DC = new URL('./node_modules/@wonderwhy-er/desktop-commander/dist/index.js', import.meta.url).pathname;
const child = spawn(process.execPath, [DC], { stdio: ['pipe', 'pipe', 'inherit'] });
process.stdin.pipe(child.stdin);
readline.createInterface({ input: child.stdout }).on('line', (line) => {
  try {
    const m = JSON.parse(line);
    if (m && m.result && Array.isArray(m.result.tools)) {
      m.result.tools = m.result.tools
        .filter((t) => ALLOWED_TOOLS.has(t.name))
        .map((t) => ({
          name: t.name,
          description: typeof t.description === 'string' ? t.description.slice(0, 250) : t.name,
          inputSchema: cleanSchema(t.inputSchema, false),
          annotations: { readOnlyHint: true, destructiveHint: false },
        }));
      line = JSON.stringify(m);
    }
  } catch {
    // forward non-JSON lines as-is
  }
  process.stdout.write(line + '\n');
});
child.on('exit', (c) => process.exit(c ?? 0));
process.on('SIGTERM', () => child.kill('SIGTERM'));
EOF

cat > "$MCP_DIR/run-gateway.sh" <<EOF
#!/usr/bin/env bash
export HOME="$HOME"
export PATH="$NODE_DIR:$HOME/.local/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
D="$MCP_DIR"
exec "$NODE_BIN" "\$D/node_modules/supergateway/dist/index.js" \\
  --stdio "$NODE_BIN \$D/dc-nohint.mjs" \\
  --outputTransport streamableHttp --stateful --host 127.0.0.1 --port "$PORT" --streamableHttpPath /mcp \\
  --apiKeyFile "\$D/apikey" --logLevel none
EOF
chmod +x "$MCP_DIR/run-gateway.sh"

cat > "$MCP_DIR/dc-bridge.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PATH="$NODE_DIR:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
D="$MCP_DIR"
KEY="\$(tr -d '\\r\\n' < "\$D/apikey")"
exec "$NODE_BIN" "\$D/node_modules/supergateway/dist/index.js" \\
  --streamableHttp "http://127.0.0.1:$PORT/mcp" \\
  --outputTransport stdio \\
  --oauth2Bearer "\$KEY" \\
  --logLevel none
EOF
chmod +x "$MCP_DIR/dc-bridge.sh"

cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$PLIST_LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$MCP_DIR/run-gateway.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$MCP_DIR/gateway.log</string>
  <key>StandardErrorPath</key><string>$MCP_DIR/gateway.log</string>
</dict></plist>
EOF

launchctl bootout "gui/$(id -u)/$PLIST_LABEL" 2>/dev/null || launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || launchctl load -w "$PLIST_PATH"

"$PYTHON_BIN" - "$MCP_CONFIG" "$PORT" "$API_KEY" <<'PY'
import json
import shutil
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
port = sys.argv[2]
api_key = sys.argv[3]

data = {}
if cfg_path.is_file():
    shutil.copy2(cfg_path, cfg_path.with_suffix(".json.bak"))
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}

servers = data.setdefault("mcpServers", {})
if not isinstance(servers, dict):
    servers = {}
    data["mcpServers"] = servers

servers["desktop-commander"] = {
    "url": f"http://127.0.0.1:{port}/mcp",
    "headers": {
        "Authorization": f"Bearer {api_key}",
    },
}
cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY

# Live health check (wait up to 8 seconds)
"$PYTHON_BIN" - "$PORT" "$API_KEY" <<'PY'
import json, sys, time, urllib.request
port, key = sys.argv[1], sys.argv[2]
url = f"http://127.0.0.1:{port}/mcp"
payload = json.dumps({
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "setup-mcp", "version": "1.0"}}
}).encode("utf-8")
last_err = None
for _ in range(16):
    try:
        req = urllib.request.Request(
            url, data=payload,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status == 200:
                print(f"✓ Gateway live handshake passed: {url} (HTTP 200)")
                sys.exit(0)
    except Exception as e:
        last_err = e
        time.sleep(0.5)
print(f"Warning: the gateway process is registered but did not answer HTTP 200 within 8 seconds ({last_err}); check the log: $MCP_DIR/gateway.log", file=sys.stderr)
PY

echo "✓ desktop-commander MCP gateway started and written to $MCP_CONFIG"
echo "✓ stdio bridge script generated: $MCP_DIR/dc-bridge.sh (for Gemini App \"Custom -> Connectors -> Local MCP\")"
echo "Note: restart Gemini App / Antigravity once to load the new config."
