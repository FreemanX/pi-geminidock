<div align="center">

<p>
  <img src="./docs/assets/logo.svg" width="68" height="68" alt="GeminiDock Logo" />
  <img src="./docs/assets/pi-logo.svg" width="68" height="68" alt="pi Logo" />
</p>

# pi-geminidock

**A fork of [GeminiDock](https://github.com/hejingzhouai/geminidock) that makes the local macOS
Gemini.app a `gemini` tool for the [pi](https://github.com/earendil-works/pi) coding agent.**

_Zero proxy · Zero-popup reuse pool · Native Swift `AXUIElement` · pi tool, skill and role · MIT_

</div>

---

> [!NOTE]
> **Credit.** GeminiDock — the native Swift Accessibility driver, the zero-popup reuse pool, the
> `gemini-app-run` CLI, the MCP server and the optional Colab GPU extension — is the work of
> [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock), MIT licensed. This
> fork builds on it and adds the pi integration, a few hardening fixes and English code text.
> The upstream guide is the reference for everything the core does.

---

## What this fork adds

Everything below is on `main`.

### 1. pi integration (`pi-subagent/`)

pi can now delegate work to Gemini through a tool, the same way it calls `bash` or `read`:

- **The `gemini` tool** — a pi extension (`pi-subagent/extensions/`) with eight parameters (`task`,
  `deliverable`, `paths`, `model`, `new_chat`, `chat`, `edits`, `background`). It spawns the `pi-gemini` CLI, maps its JSON
  outcome to the model-facing result, streams progress while Gemini runs (or returns right after
  dispatch with `background: true` and delivers the result as a follow-up), and kills the CLI's
  process group on abort.
- **`/gemini <task>`** — a slash command for handing a task over by hand. It expands
  `/skill:gemini` into the turn, so the skill body is in context before the agent writes the
  brief.
- **`/gemini-team <task>`** — a slash command for running a task through the `gemini-team`
  workflow. It expands `/skill:gemini-team` and states that the user deliberately asked for
  the team, so the agent orchestrates instead of doing the work itself.
- **The `gemini` skill** — carries the routing discipline: when to delegate, when to keep the
  work on pi, the session-chat rules, the read-only-by-default boundary, exit codes and limits. Its
  body is read on demand, so it costs only its frontmatter.
- **The `gemini` role** — gives a `workflow_bg` child the tool, so a workflow step can delegate
  to Gemini with no harness change.
- **The `gemini-team` skill** — a general-purpose orchestration skill for the pi agent: pi runs a
  request through up to four Gemini chats — consultant (designs and plans), executor (builds the
  deliverable), challenger (grills plans, reviews deliverables) and verifier (checks the
  deliverable against the specification). The four role prompts ship in
  `pi-subagent/skills/gemini-team/roles/` and are forwarded to Gemini in the task prompt.
- **`pi-gemini`** — the CLI wrapper (`run` / `isolate` / `status`) over `gemini_core.py`.
- **`gemini_core.py`** — brief assembly, dispatch, exit-code mapping, model selection, the
  atomic `.gemini-task/` isolation hook, and the session-chat store.
- **Session chats** — each pi session owns its own Gemini chats and runs up to **4 at once**.
  The first call opens a chat and the outcome names it; later calls continue the most recent
  free chat so context carries over; parallel calls fan out across chats with no extra argument.
  Chats are never reused across pi sessions; `chat` continues a specific chat and `new_chat: true` opens a fresh one.

Design and interfaces: [docs/design-pi-subagent.md](./docs/design-pi-subagent.md). Install and
usage: [pi-subagent/README.md](./pi-subagent/README.md).

### 2. Hardening

- Recursive deletion now requires a marker **file** (`uninstall.sh`, `setup-mcp.sh`,
  `setup-colab.sh`).
- Non-object JSON no longer crashes the MCP servers (`mcp_server.py`, `colab_mcp_bridge.py`).
- `status(task_id)` rejects path traversal (`mcp_server.py`).
- The sheet button is verified before it is pressed (`ax_helper.swift`).

Each fix has a regression test.

### 3. English code text

Chinese prompts and messages in the source are translated to English. Prompts and parsers
accept both languages, while UI labels and the hand-back markers stay as data.

### 4. Code quality

The fork's code and the upstream Python files were refactored for complexity (no behavior
change): `measure_slop` on the repository went from erosion 0.605 / cognitive complexity 0.725
with 22 functions over cyclomatic complexity 10, to erosion 0.000 / 0.157 with none.

---

## How pi uses Gemini

```
  pi agent  (main session, or a workflow_bg child)
     │  calls the `gemini` tool
     ▼
  gemini tool  (pi extension: ~/.pi/agent/extensions/gemini-dock)
     │  spawns
     ▼
  pi-gemini  (CLI over gemini_core.py)
     │  spawns
     ▼
  gemini-app-run  →  /Applications/Gemini.app  (Task mode)
     │
     ▼
  <project>/.gemini-task/<task_id>/result.md   (plus any artifact the brief named)
```

**One core, two thin callers.** `gemini_core.py` owns brief assembly, dispatch, exit-code
mapping, model selection and the isolation hook. The `pi-gemini` CLI exposes it, and the pi
extension calls the CLI. Nothing else duplicates that logic.

**Isolation.** Gemini writes, the main agent reviews. Before every dispatch the tool makes
`<project>/.gemini-task/` un-committable, by appending a single entry to the repository's
shared git exclude (or `.gitignore` with `--tracked`). By default Gemini leaves project files
alone; with `edits: true` it may make scoped changes and commit on a working branch when
asked, and it never pushes. Treat Gemini's output and any diff as inputs to review before
keeping or merging.

**It is slow.** One call can take minutes (15 minutes by default). By default the tool blocks
and streams progress (a cancelled turn kills the CLI's process group); pass `background: true`
to return right after dispatch and receive the outcome later as a follow-up message.

### Install

1. Install the GeminiDock core first (see the upstream guide):
   ```bash
   git clone https://github.com/FreemanX/pi-geminidock.git
   cd pi-geminidock
   bash install.sh --add-path
   ```
   Then grant Accessibility to `gemini-ax-helper` and your host app, and link a parent folder in
   Gemini.app (`Settings → Tasks → Connected Folders`). The pi tool opens its own chat per
   session and needs no pool slot; the `gemini-app-run` CLI and the MCP server still dispatch
   through the reuse pool, and a linked parent with no free slot cannot dispatch without one
   (exit 13):
   ```bash
   gemini-app-run prepare-pool --dir <linked-parent> --count 2   # only for the CLI/MCP path
   ```

2. Install the pi side (details in [pi-subagent/README.md](./pi-subagent/README.md)):
   ```bash
   INSTALL=~/.local/share/geminidock/pi-subagent
   mkdir -p "$INSTALL" ~/.local/bin ~/.pi/agent/extensions/gemini-dock \
            ~/.pi/agent/skills/gemini ~/.pi/agent/skills/gemini-team ~/.pi/agent/subagents
   cp -R pi-subagent/. "$INSTALL/"
   ln -sf "$INSTALL/pi-gemini" ~/.local/bin/pi-gemini
   cp -R pi-subagent/extensions/. ~/.pi/agent/extensions/gemini-dock/
   cp pi-subagent/skills/gemini/SKILL.md ~/.pi/agent/skills/gemini/SKILL.md
   cp -R pi-subagent/skills/gemini-team/. ~/.pi/agent/skills/gemini-team/
   cp pi-subagent/role/gemini.md ~/.pi/agent/subagents/gemini.md
   ```
   Restart pi, or `/reload` the extensions and skills.

### Use

The agent calls the `gemini` tool; you can call `/gemini <task>`. A workflow child gets the tool
through the `gemini` role:

```js
const review = await agent("Review the auth module for correctness.", { role: "gemini" });
```

Give Gemini a brief, not a one-line query: it is an autonomous agent and plans its own steps.
It can read files under the linked folder, run shell commands and Python on this Mac, produce
images, charts, documents and HTML reports, use Google Workspace, and more — the skill carries
the routing rule and the limits.

Each pi session keeps its own Gemini chats (up to 4 running at once): the first call opens one
and names it in the outcome, later calls continue it so context carries over, and parallel
calls spread across chats. Pass `chat` to continue a specific chat or `new_chat: true` to start a fresh chat for an unrelated task. Project files are read-only by default; pass `edits: true` to allow scoped project edits.

Opening a new chat goes through Gemini.app's folder menu, so the app briefly takes focus
(under a second, then the previous app is restored). Continuing an existing chat runs in the
background and does not take focus.

When Gemini asks for confirmation (a command run, computer use), the running call says so in
its progress line; answer the card in Gemini.app and the task continues. If the card is still
open after five minutes the call stops and reports `blocked` (exit 17).

The result is text plus any file Gemini produced (its path is named in the result). Files land
under `.gemini-task/`, which is git-excluded; read them straight from that path.

---

## Using the core without pi

Everything GeminiDock offers is still here and unchanged: the `gemini-app-run` CLI, the
concurrent stdio MCP server (`dispatch` / `followup` / `status`), the `gemini-app` skill and the
optional Colab GPU and `desktop-commander` gateway extensions.

- Host agents (Antigravity, Codex, Claude Code, Cursor): [docs/agents.md](./docs/agents.md)
- CLI, exit codes, environment variables, MCP schema: [docs/reference.md](./docs/reference.md)
- macOS install, permissions and troubleshooting: [docs/setup.md](./docs/setup.md)
- Colab GPU extension: [docs/colab-mcp.md](./docs/colab-mcp.md)
- Network gateway: [docs/network-mcp.md](./docs/network-mcp.md)
- Upstream project and its full guide (Chinese): [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)

---

## Security caveat

Gemini runs as a full agent on this Mac and is **not sandboxed**:

- The Gemini.app grant is the **linked folder**, usually a *parent*, so it can read sibling
  projects.
- **It can run shell commands as you.** Verified: an unattended task returned real `uname` and
  `sw_vers` output. It can also drive macOS apps through the UI.

So delegating to Gemini is delegating to a shell with your permissions. The brief's scope rules
and the isolation hook protect the repository and the review workflow, **not the machine**. Link
the project itself instead of the parent to narrow the folder grant; that does not narrow shell
access. Details: [pi-subagent/README.md](./pi-subagent/README.md#security-caveat).

---

## Repository layout

```text
pi-subagent/                  pi integration: extension, skill, role, core, CLI, tests
docs/design-pi-subagent.md    pi integration design (interfaces, brief contract, isolation)
docs/design-context.md        verified environment facts the design rests on
gemini-app-run                core CLI: fair lock, reuse pool, anti-cross-talk, draft safety
ax_helper.swift               native Swift AXUIElement helper
mcp_server.py                 concurrent stdio MCP server
colab_mcp_bridge.py           Colab MCP bridge (headless + browser modes)
install.sh / uninstall.sh     install and uninstall
scripts/                      setup-agent.sh and doctor.sh
skills/                       gemini-app and colab-gpu skills
docs/                         upstream guides (Chinese) and the pi design docs
examples/                     brief template and host MCP config examples
test_*.py                     core unit tests
```

---

## License

MIT. The original GeminiDock project and its authors retain the credit; see
[LICENSE](./LICENSE) and [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock).
