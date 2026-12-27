#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
SKIP_CHECK=0
NO_COMPILE=0
ADD_PATH=0
INSTALL_DIR="${GEMINIDOCK_DIR:-${GEMINI_APP_KIT_DIR:-$HOME/.local/share/geminidock}}"

usage() {
  cat <<'EOF'
Usage: bash install.sh [OPTIONS]

Install GeminiDock to ~/.local/share/geminidock and create the ~/.local/bin/geminidock and ~/.local/bin/gemini-app-run symlinks.
Requires: Apple Silicon Mac (arm64) + macOS 15 (Sequoia)+ + /Applications/Gemini.app, compatible with the system Python 3.9+.

Options:
  --dry-run        Dry run: print the actions without writing to disk or touching Gemini.app
  --skip-check     Skip the gemini-app-run check self-test after install
  --no-compile     Skip recompiling even if swiftc is found (arm64 only)
  --add-path       If ~/.local/bin is not on PATH, append it to the current shell config file
  --prefix <dir>   Custom install directory (default ~/.local/share/geminidock)
  -h, --help       Show help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --skip-check) SKIP_CHECK=1; shift ;;
    --no-compile) NO_COMPILE=1; shift ;;
    --add-path) ADD_PATH=1; shift ;;
    --prefix)
      if [[ $# -lt 2 ]]; then
        echo "Error: --prefix requires a directory path" >&2
        exit 2
      fi
      INSTALL_DIR="$2"
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Unknown argument: $1 (use --help for usage)" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
BIN_LINK="$BIN_DIR/gemini-app-run"
DOCK_LINK="$BIN_DIR/geminidock"

echo "=== Installing GeminiDock ==="

# 1. OS and architecture check (macOS 15+ & Apple Silicon arm64, matching the official Gemini.app minimum)
OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
MACOS_VER="$(sw_vers -productVersion 2>/dev/null || echo 'unknown')"
MACOS_MAJOR="${MACOS_VER%%.*}"

if [[ "$OS_NAME" != "Darwin" ]]; then
  echo "Error: this tool supports macOS only (current: ${OS_NAME})" >&2
  exit 1
fi
if [[ "$ARCH_NAME" != "arm64" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] Warning: non-Apple-Silicon architecture detected (${ARCH_NAME}). The official /Applications/Gemini.app supports Apple Silicon (M-series chips) only, not Intel Macs."
  else
    echo "Error: non-Apple-Silicon architecture detected (${ARCH_NAME})." >&2
    echo "The official /Applications/Gemini.app supports Apple Silicon (M1/M2/M3/M4+) only, not Intel x86 Macs." >&2
    exit 1
  fi
fi
if [[ "$MACOS_MAJOR" =~ ^[0-9]+$ && "$MACOS_MAJOR" -lt 15 ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] Warning: current macOS ${MACOS_VER} is below 15.0; the official /Applications/Gemini.app requires macOS 15 (Sequoia)."
  else
    echo "Error: current macOS version is ${MACOS_VER}; the official /Applications/Gemini.app requires macOS 15 (Sequoia) or later." >&2
    exit 1
  fi
fi
echo "✓ Detected macOS ${MACOS_VER} (${ARCH_NAME})"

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
  echo "Error: no runnable python3 found. Install Xcode Command Line Tools (xcode-select --install) or Homebrew Python." >&2
  exit 1
fi
PY_VER="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")' 2>/dev/null || echo 'unknown')"
echo "✓ Detected Python ${PY_VER} (${PYTHON_BIN})"

if [[ ! -d "/Applications/Gemini.app" ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] Note: /Applications/Gemini.app not found (install the Gemini desktop app before real use)."
  else
    echo "Error: /Applications/Gemini.app not found; install and sign in to the Gemini desktop app first." >&2
    exit 1
  fi
else
  GEMINI_VER="$(defaults read /Applications/Gemini.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null || echo 'unknown')"
  echo "✓ Detected /Applications/Gemini.app (v${GEMINI_VER})"
fi

# 2. Copy core files and scripts to $INSTALL_DIR
FILES_TO_COPY=(
  "gemini-app-run"
  "ax_helper.swift"
  "run_status.py"
  "mcp_server.py"
  "colab_mcp_bridge.py"
  "setup-mcp.sh"
  "setup-colab.sh"
  "install.sh"
  "uninstall.sh"
  "README.md"
  "README.en.md"
  "README.txt"
  "MAIN-USE.md"
  "AGENTS-snippet.md"
  "LICENSE"
)

SCRIPT_REAL="$(cd "$SCRIPT_DIR" && pwd -P)"
SAME_DIR=0
if [[ -d "$INSTALL_DIR" ]]; then
  INSTALL_REAL="$(cd "$INSTALL_DIR" && pwd -P)"
  if [[ "$SCRIPT_REAL" == "$INSTALL_REAL" ]]; then
    SAME_DIR=1
  fi
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] would create directories: $INSTALL_DIR and $BIN_DIR"
  if [[ "$SAME_DIR" -eq 1 ]]; then
    echo "[dry-run] running in place inside the install directory; would skip the file copy and go straight to permission and compile checks"
  else
    echo "[dry-run] would copy core files, skills/ and scripts/ to: $INSTALL_DIR"
  fi
else
  mkdir -p "$INSTALL_DIR" "$BIN_DIR"
  INSTALL_REAL="$(cd "$INSTALL_DIR" && pwd -P)"
  if [[ "$SCRIPT_REAL" == "$INSTALL_REAL" ]]; then
    SAME_DIR=1
  fi
  if [[ "$SAME_DIR" -eq 1 ]]; then
    echo "Running in place inside the install directory; skipping the file copy (existing files and subdirectories are kept)"
  else
    for f in "${FILES_TO_COPY[@]}"; do
      if [[ -e "$SCRIPT_DIR/$f" ]]; then
        cp -f "$SCRIPT_DIR/$f" "$INSTALL_DIR/$f"
      fi
    done
    for d in skills scripts examples docs; do
      if [[ -d "$SCRIPT_DIR/$d" ]]; then
        rm -rf "$INSTALL_DIR/$d"
        cp -R "$SCRIPT_DIR/$d" "$INSTALL_DIR/$d"
      fi
    done
  fi
  chmod +x "$INSTALL_DIR/gemini-app-run"
  [[ -f "$INSTALL_DIR/setup-mcp.sh" ]] && chmod +x "$INSTALL_DIR/setup-mcp.sh"
  [[ -f "$INSTALL_DIR/setup-colab.sh" ]] && chmod +x "$INSTALL_DIR/setup-colab.sh"
  [[ -f "$INSTALL_DIR/install.sh" ]] && chmod +x "$INSTALL_DIR/install.sh"
  [[ -f "$INSTALL_DIR/uninstall.sh" ]] && chmod +x "$INSTALL_DIR/uninstall.sh"
  [[ -f "$INSTALL_DIR/mcp_server.py" ]] && chmod +x "$INSTALL_DIR/mcp_server.py"
  [[ -f "$INSTALL_DIR/colab_mcp_bridge.py" ]] && chmod +x "$INSTALL_DIR/colab_mcp_bridge.py"
  if [[ -d "$INSTALL_DIR/scripts" ]]; then
    chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
  fi
fi

# 3. Compile or reuse gemini-ax-helper (atomic replace, to avoid inheriting the downloaded package's Gatekeeper com.apple.quarantine attribute)
HAS_SWIFTC=0
if command -v swiftc >/dev/null 2>&1; then
  HAS_SWIFTC=1
fi

if [[ "$HAS_SWIFTC" -eq 1 && "$NO_COMPILE" -eq 0 ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] swiftc found; would cleanly compile $INSTALL_DIR/gemini-ax-helper from ax_helper.swift for ${ARCH_NAME} (no quarantine flag)"
  else
    echo "swiftc found; compiling gemini-ax-helper from source for ${ARCH_NAME}..."
    TMP_HELPER="$INSTALL_DIR/.gemini-ax-helper.tmp.$$"
    rm -f "$TMP_HELPER"
    swiftc -O -framework Cocoa -framework ApplicationServices \
      "$INSTALL_DIR/ax_helper.swift" -o "$TMP_HELPER"
    chmod +x "$TMP_HELPER"
    rm -f "$INSTALL_DIR/gemini-ax-helper"
    mv -f "$TMP_HELPER" "$INSTALL_DIR/gemini-ax-helper"
    echo "✓ gemini-ax-helper (${ARCH_NAME}) compiled (clean local build, no Gatekeeper block)"
  fi
else
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] swiftc not found or --no-compile given; would reuse the precompiled arm64 gemini-ax-helper"
  else
    if [[ ! -f "$SCRIPT_DIR/gemini-ax-helper" ]]; then
      echo "Error: swiftc not found and no precompiled gemini-ax-helper in the directory. Run xcode-select --install and retry." >&2
      exit 1
    fi
    if [[ "$SAME_DIR" -eq 0 ]]; then
      rm -f "$INSTALL_DIR/gemini-ax-helper"
      cp "$SCRIPT_DIR/gemini-ax-helper" "$INSTALL_DIR/gemini-ax-helper"
    fi
    chmod +x "$INSTALL_DIR/gemini-ax-helper"
    echo "swiftc not found or compilation skipped; reused the precompiled gemini-ax-helper (arm64)"
    if xattr -p com.apple.quarantine "$INSTALL_DIR/gemini-ax-helper" >/dev/null 2>&1; then
      echo "Note: the precompiled binary has a macOS download quarantine flag (may trigger an \"Apple cannot verify\" block)."
      echo "      Install Xcode Command Line Tools (xcode-select --install) and rerun bash install.sh to build locally."
    fi
  fi
fi

# 4. Create the ~/.local/bin/gemini-app-run symlink and check PATH
detect_shell_rc() {
  local sh_name
  sh_name="$(basename "${SHELL:-/bin/zsh}")"
  case "$sh_name" in
    zsh) echo "$HOME/.zshrc" ;;
    bash)
      if [[ -f "$HOME/.bash_profile" ]]; then
        echo "$HOME/.bash_profile"
      else
        echo "$HOME/.bashrc"
      fi
      ;;
    fish) echo "$HOME/.config/fish/config.fish" ;;
    *) echo "$HOME/.profile" ;;
  esac
}

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[dry-run] would create symlinks: $DOCK_LINK and $BIN_LINK -> $INSTALL_DIR/gemini-app-run"
  echo "[dry-run] verify the CLI entry point: $SCRIPT_DIR/gemini-app-run --help"
  "$SCRIPT_DIR/gemini-app-run" --help >/dev/null
  echo "✓ [dry-run] gemini-app-run --help works"
else
  ln -sf "$INSTALL_DIR/gemini-app-run" "$BIN_LINK"
  ln -sf "$INSTALL_DIR/gemini-app-run" "$DOCK_LINK"
  echo "✓ Installed command symlinks: $DOCK_LINK and $BIN_LINK -> $INSTALL_DIR/gemini-app-run"
  if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    SHELL_RC="$(detect_shell_rc)"
    SH_NAME="$(basename "${SHELL:-/bin/zsh}")"
    if [[ "$SH_NAME" == "fish" ]]; then
      PATH_LINE='fish_add_path $HOME/.local/bin'
    else
      PATH_LINE='export PATH="$HOME/.local/bin:$PATH"'
    fi
    if [[ "$ADD_PATH" -eq 1 ]]; then
      mkdir -p "$(dirname "$SHELL_RC")"
      if ! grep -Fq "$BIN_DIR" "$SHELL_RC" 2>/dev/null && ! grep -Fq '.local/bin' "$SHELL_RC" 2>/dev/null; then
        printf '\n# GeminiDock\n%s\n' "$PATH_LINE" >> "$SHELL_RC"
        echo "✓ Wrote ~/.local/bin to ${SHELL_RC} (restart the terminal or run source ${SHELL_RC} to apply)"
      fi
    else
      echo ""
      echo "Note: ${BIN_DIR} is not on PATH; add the following line to ${SHELL_RC} (or rerun with --add-path):"
      echo "  $PATH_LINE"
    fi
  fi
fi

# 5. Guide the next configuration steps
echo ""
echo "=== Next steps (read this first time) ==="
echo "1. Connect a host Agent (Antigravity / Codex / Claude Code / Cursor):"
echo "   bash $INSTALL_DIR/scripts/setup-agent.sh --agent antigravity"
echo "   bash $INSTALL_DIR/scripts/setup-agent.sh --agent codex"
echo "   # or configure every detected host at once:"
echo "   bash $INSTALL_DIR/scripts/setup-agent.sh --agent all"
echo ""
echo "2. Enable the macOS Accessibility permission (System Settings -> Privacy & Security -> Accessibility; on macOS 27.3+ you can also scope it to Gemini.app only under \"System and App Protection Overrides\"):"
echo "   Check your host app (Antigravity / ChatGPT(Codex) / Warp / Terminal / iTerm2 / VS Code / Cursor)"
echo "   and $INSTALL_DIR/gemini-ax-helper"
echo "   Tip: if a host app was updated, select it, click \"-\" to remove it, then add it again."
echo ""
echo "3. In Gemini App, add your project parent directory (e.g. ~/projects or ~/work) under Settings -> Tasks -> Linked folders, then pre-create slots:"
echo "   gemini-app-run prepare-pool --dir ~/projects --count 2"
echo "   bash $INSTALL_DIR/scripts/doctor.sh"
echo ""

if [[ "$DRY_RUN" -eq 0 && "$SKIP_CHECK" -eq 0 ]]; then
  echo "4. Running a quick self-check (gemini-app-run check)..."
  set +e
  "$BIN_LINK" check
  CHECK_RC=$?
  set -e
  if [[ "${CHECK_RC}" -ne 0 ]]; then
    echo ""
    echo "Note: check returned exit code ${CHECK_RC} (on a first install the Accessibility permission is usually not granted or the parent directory is not linked yet; finish steps 2 and 3 above, then run doctor.sh)."
  fi
fi

echo ""
echo "Installation complete."
