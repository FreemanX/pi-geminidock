#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"
PORT="${GEMINI_APP_DC_PORT:-18765}"
PASS=0
WARN=0
FAIL=0

ok()   { PASS=$((PASS+1)); printf "  [OK]   %s\n" "$1"; }
warn() { WARN=$((WARN+1)); printf "  [WARN] %s\n" "$1"; }
fail() { FAIL=$((FAIL+1)); printf "  [FAIL] %s\n" "$1"; }
info() { printf "  [INFO] %s\n" "$1"; }

echo "================================================================"
echo "  GeminiDock environment check (doctor)"
echo "================================================================"

echo ""
echo "1. System and runtime environment"
OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [[ "$OS_NAME" == "Darwin" ]]; then
  MACOS_VER="$(sw_vers -productVersion 2>/dev/null || echo 'unknown')"
  MACOS_MAJOR="${MACOS_VER%%.*}"
  if [[ "$ARCH_NAME" != "arm64" ]]; then
    fail "Intel (${ARCH_NAME}) Mac detected: the official /Applications/Gemini.app supports Apple Silicon (arm64) only"
  elif [[ "$MACOS_MAJOR" =~ ^[0-9]+$ && "$MACOS_MAJOR" -lt 15 ]]; then
    fail "current macOS ${MACOS_VER} is below 15.0: the official /Applications/Gemini.app requires macOS 15 (Sequoia)"
  else
    ok "macOS ${MACOS_VER} (${ARCH_NAME})"
  fi
else
  fail "non-macOS system (${OS_NAME})"
fi

if command -v python3 >/dev/null 2>&1; then
  PY_BIN="$(command -v python3)"
  PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
  ok "Python ${PY_VER} (${PY_BIN})"
else
  fail "python3 not found"
fi

if command -v swiftc >/dev/null 2>&1; then
  ok "swiftc available ($(swiftc --version 2>&1 | head -n 1))"
else
  warn "swiftc not found (run xcode-select --install to build locally and avoid Gatekeeper blocks)"
fi

echo ""
echo "2. Install directory and binary integrity"
if [[ -x "$INSTALL_DIR/gemini-app-run" ]]; then
  ok "main entry point ready: $INSTALL_DIR/gemini-app-run"
else
  fail "$INSTALL_DIR/gemini-app-run is not installed (run bash install.sh first)"
fi

if [[ -L "$HOME/.local/bin/geminidock" && -L "$HOME/.local/bin/gemini-app-run" ]]; then
  ok "CLI symlinks ready: geminidock & gemini-app-run (~/.local/bin)"
elif [[ -L "$HOME/.local/bin/gemini-app-run" ]]; then
  ok "CLI symlink ready: $HOME/.local/bin/gemini-app-run"
else
  warn "missing symlinks $HOME/.local/bin/geminidock / gemini-app-run"
fi

if [[ ":$PATH:" == *":$HOME/.local/bin:"* ]]; then
  ok "\$HOME/.local/bin is on PATH"
else
  warn "\$HOME/.local/bin is not on the current PATH"
fi

HELPER_BIN="$INSTALL_DIR/gemini-ax-helper"
if [[ -x "$HELPER_BIN" ]]; then
  ARCHS="$(lipo -archs "$HELPER_BIN" 2>/dev/null || echo 'unknown')"
  if [[ "$ARCHS" == *"$ARCH_NAME"* ]]; then
    ok "gemini-ax-helper architecture matches (${ARCHS})"
  else
    fail "gemini-ax-helper architecture (${ARCHS}) does not match the current Mac (${ARCH_NAME}); run bash install.sh to rebuild"
  fi
  if xattr -p com.apple.quarantine "$HELPER_BIN" >/dev/null 2>&1; then
    warn "gemini-ax-helper has the com.apple.quarantine flag and may trigger a Gatekeeper block (rerun bash install.sh with swiftc)"
  else
    ok "gemini-ax-helper has no Gatekeeper quarantine flag"
  fi
else
  fail "missing $HELPER_BIN"
fi

echo ""
echo "3. Gemini.app status"
if [[ -d "/Applications/Gemini.app" ]]; then
  GVER="$(defaults read /Applications/Gemini.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null || echo 'unknown')"
  ok "/Applications/Gemini.app installed (v${GVER})"
  if pgrep -x "Gemini" >/dev/null 2>&1; then
    ok "Gemini.app is running"
  else
    warn "Gemini.app is not running (the first dispatch starts it in the background; you can also open it manually)"
  fi
else
  fail "/Applications/Gemini.app not found"
fi

echo ""
echo "4. macOS Accessibility permission (TCC) and host-process detection"
HOST_CHAIN=""
p=$$
while [[ "$p" -gt 1 ]] 2>/dev/null; do
  comm="$(ps -o comm= -p "$p" 2>/dev/null | sed 's/^[[:space:]]*//' || true)"
  if [[ "$comm" == *".app/"* ]]; then
    app_name="$(echo "$comm" | sed -E 's#.*/([^/]+\.app)/.*#\1#')"
    HOST_CHAIN="$app_name"
  fi
  p="$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ' || echo 1)"
done
if [[ -n "$HOST_CHAIN" ]]; then
  ok "detected current host app: ${HOST_CHAIN}"
fi

if [[ -x "$HELPER_BIN" ]]; then
  set +e
  CHECK_OUT="$("$INSTALL_DIR/gemini-app-run" check 2>&1)"
  CHECK_RC=$?
  set -e
  if [[ "${CHECK_RC}" -eq 0 ]]; then
    ok "Accessibility permission and Gemini.app status self-check passed"
  else
    fail "gemini-app-run check returned exit code ${CHECK_RC}"
    echo "         Details: $(echo "$CHECK_OUT" | head -n 2 | tr '\n' ' ')"
    if [[ "${CHECK_RC}" -eq 10 ]]; then
      echo "         Fix: open System Settings -> Privacy & Security -> Accessibility and check ${HOST_CHAIN:-the current terminal/host app} and $HELPER_BIN"
      echo "               On macOS 27.3+, also check the \"System and App Protection Overrides\" group (it supports scoping the grant to Gemini.app only)."
      echo "               If an app was upgraded and the toggle is already on, click \"-\" to remove it, then \"+\" to add it again."
    fi
  fi
fi

echo ""
echo "5. Linked folders and session reuse pool"
if [[ -x "$HELPER_BIN" ]]; then
  MOUNT_JSON="$("$HELPER_BIN" resolve-mount --dir "$HOME" 2>/dev/null || true)"
  python3 - "$MOUNT_JSON" <<'PY' || true
import json, sys
try:
    d = json.loads(sys.argv[1])
except Exception:
    print("  [WARN] cannot parse Gemini.app linked folders")
    sys.exit(0)
folders = d.get("connected_folders") or []
alias = d.get("active_user_alias") or ""
acct_tag = f" (account {alias})" if alias else ""
if folders:
    print(f"  [OK]   Gemini.app{acct_tag} has {len(folders)} linked directories: {', '.join(folders)}")
else:
    print(f"  [WARN] Gemini.app{acct_tag} has no project parent directory linked (add one in Gemini App under Settings -> Tasks -> Linked folders)")
PY
fi

if [[ -x "$INSTALL_DIR/gemini-app-run" ]]; then
  POOL_OUT="$("$INSTALL_DIR/gemini-app-run" pool-status 2>&1 || true)"
  if [[ "$POOL_OUT" == *"status=idle"* ]]; then
    IDLE_CNT="$(echo "$POOL_OUT" | grep -c "status=idle" || true)"
    ok "session reuse pool has ${IDLE_CNT} idle slots"
  else
    warn "session reuse pool has no idle slots (run gemini-app-run prepare-pool --dir <linked-parent-dir> --count 2)"
  fi
fi

echo ""
echo "6. Host Agent integration and live MCP handshake"
if [[ -f "$HOME/.gemini/config/mcp_config.json" ]] && grep -q '"gemini-app"' "$HOME/.gemini/config/mcp_config.json"; then
  ok "Antigravity MCP configured (~/.gemini/config/mcp_config.json)"
else
  warn "Antigravity MCP not configured (run bash scripts/setup-agent.sh --agent antigravity)"
fi

if [[ -f "$HOME/.agents/skills/gemini-app/SKILL.md" ]]; then
  ok "generic Skill installed (~/.agents/skills/gemini-app/SKILL.md)"
else
  warn "generic Skill not installed"
fi

if [[ -d "$HOME/.gemini/config/skills/gemini-app" ]]; then
  warn "found ~/.gemini/config/skills/gemini-app (may be misread by Gemini App; move it to ~/.agents/skills/gemini-app)"
fi

if [[ -f "$HOME/.codex/config.toml" ]] && grep -q '\[mcp_servers\.gemini-app\]' "$HOME/.codex/config.toml"; then
  ok "Codex MCP configured (~/.codex/config.toml)"
else
  warn "Codex MCP not configured (run bash scripts/setup-agent.sh --agent codex)"
fi

if [[ -f "$INSTALL_DIR/mcp_server.py" ]]; then
  set +e
  MCP_TEST="$(python3 - "$INSTALL_DIR/mcp_server.py" <<'PY' 2>&1
import json, subprocess, sys
reqs = [
    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"doctor","version":"1.0"}}},
    {"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}},
]
p = subprocess.run([sys.executable, sys.argv[1]], input="\n".join(json.dumps(r) for r in reqs)+"\n", text=True, capture_output=True, timeout=10)
if p.returncode != 0:
    print(p.stderr.strip()); sys.exit(1)
resps = [json.loads(l) for l in p.stdout.strip().splitlines()]
tools = [t["name"] for t in resps[1]["result"]["tools"]]
print(",".join(tools))
PY
)"
  MCP_RC=$?
  set -e
  if [[ "${MCP_RC}" -eq 0 ]]; then
    ok "mcp_server.py stdio handshake passed, tools exposed: ${MCP_TEST}"
  else
    fail "mcp_server.py handshake failed: ${MCP_TEST}"
  fi
fi

echo ""
echo "7. Optional network gateway (desktop-commander)"
if launchctl list "com.gemini-app.mcp-gateway" >/dev/null 2>&1; then
  ok "LaunchAgent com.gemini-app.mcp-gateway is running"
  KEY_FILE="$INSTALL_DIR/mcp-gateway/apikey"
  if [[ -f "$KEY_FILE" ]]; then
    KEY="$(tr -d '\r\n' < "$KEY_FILE")"
    if python3 - "$PORT" "$KEY" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
req = urllib.request.Request(
    f"http://127.0.0.1:{sys.argv[1]}/mcp",
    data=json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"doctor","version":"1.0"}}}).encode(),
    headers={"Authorization": f"Bearer {sys.argv[2]}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=5) as r:
    assert r.status == 200
PY
    then
      ok "desktop-commander HTTP gateway 127.0.0.1:${PORT}/mcp handshake passed (HTTP 200)"
    else
      warn "desktop-commander gateway port 127.0.0.1:${PORT} did not answer HTTP 200"
    fi
  fi
  if [[ -x "$INSTALL_DIR/mcp-gateway/dc-bridge.sh" ]]; then
    ok "Gemini App local MCP stdio bridge ready: $INSTALL_DIR/mcp-gateway/dc-bridge.sh"
  fi
else
  warn "optional desktop-commander gateway not installed (run bash setup-mcp.sh for host network commands)"
fi

echo ""
echo "8. Optional Colab GPU extension (headless google-colab-cli + browser colab-mcp)"
COLAB_CLI="$INSTALL_DIR/colab-mcp/.cli-venv/bin/colab"
COLAB_BIN="$INSTALL_DIR/colab-mcp/.venv/bin/colab-mcp"
COLAB_BRIDGE="$INSTALL_DIR/colab_mcp_bridge.py"
if [[ ( -x "$COLAB_CLI" || -x "$COLAB_BIN" ) && -f "$COLAB_BRIDGE" ]]; then
  if [[ -x "$COLAB_CLI" ]]; then
    CLI_VER="$("$COLAB_CLI" version 2>/dev/null | head -n 1 || echo 'ok')"
    ok "headless google-colab-cli runtime ready: $COLAB_CLI (${CLI_VER})"
  else
    warn "headless google-colab-cli not installed (run bash setup-colab.sh to enable headless GPU mode)"
  fi
  if [[ -x "$COLAB_BIN" ]]; then
    ok "browser colab-mcp runtime ready: $COLAB_BIN"
  fi
  if [[ -f "$HOME/.gemini/config/mcp_config.json" ]] && grep -q '"colab-mcp"' "$HOME/.gemini/config/mcp_config.json"; then
    ok "Antigravity colab-mcp configured"
  fi
  if [[ -f "$HOME/.codex/config.toml" ]] && grep -q '\[mcp_servers\.colab-mcp\]' "$HOME/.codex/config.toml"; then
    ok "Codex colab-mcp configured"
  fi
  if [[ -f "$HOME/.agents/skills/colab-gpu/SKILL.md" ]]; then
    ok "colab-gpu Skill installed (~/.agents/skills/colab-gpu/SKILL.md)"
  fi
  set +e
  COLAB_TEST="$(python3 - "$COLAB_BRIDGE" "$COLAB_BIN" "$COLAB_CLI" <<'PY' 2>&1
import json, os, subprocess, sys
bridge, colab_bin, colab_cli = sys.argv[1], sys.argv[2], sys.argv[3]
env = os.environ.copy()
env["GEMINIDOCK_COLAB_MCP_BIN"] = colab_bin
env["GEMINIDOCK_COLAB_CLI_BIN"] = colab_cli
p = subprocess.Popen([sys.executable, bridge], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
try:
    def rpc(obj):
        p.stdin.write(json.dumps(obj) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())
    rpc({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"doctor","version":"2.0"}}})
    p.stdin.write(json.dumps({"jsonrpc":"2.0","method":"notifications/initialized"}) + "\n")
    p.stdin.flush()
    r2 = rpc({"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}})
    tools = [t["name"] for t in r2["result"]["tools"]]
    r3 = rpc({"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"colab_headless_status","arguments":{}}})
    hs = json.loads(r3["result"]["content"][0]["text"])
    if os.access(colab_bin, os.X_OK):
        r4 = rpc({"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"colab_status","arguments":{}}})
        bs = json.loads(r4["result"]["content"][0]["text"])
        if not bs.get("upstream_running"):
            print(bs.get("error") or "upstream not running"); sys.exit(1)
    auth_flag = "AUTH_OK" if hs.get("authenticated") else "AUTH_NEEDED"
    print(f"{auth_flag}|{len(tools)}|{','.join(tools)}")
finally:
    p.terminate()
    try:
        p.wait(timeout=3)
    except Exception:
        p.kill()
PY
)"
  COLAB_RC=$?
  set -e
  if [[ "${COLAB_RC}" -eq 0 ]]; then
    AUTH_FLAG="${COLAB_TEST%%|*}"
    REST="${COLAB_TEST#*|}"
    TOOL_CNT="${REST%%|*}"
    ok "colab_mcp_bridge.py stdio handshake passed (${TOOL_CNT} dual-mode tools exposed)"
    if [[ "$AUTH_FLAG" == "AUTH_OK" ]]; then
      ok "headless Colab CLI is signed in (can request GPU/TPU headlessly)"
    else
      info "headless Colab CLI has not completed one-time login (run colab whoami once in a terminal for permanent headless auth)"
    fi
  else
    fail "colab_mcp_bridge.py handshake failed: ${COLAB_TEST}"
  fi
else
  info "optional Colab GPU extension not installed (run bash setup-colab.sh to offload GPU/Python compute to Colab headlessly)"
fi

echo ""
echo "================================================================"
echo "  Summary: PASS=${PASS}  WARN=${WARN}  FAIL=${FAIL}"
echo "================================================================"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
