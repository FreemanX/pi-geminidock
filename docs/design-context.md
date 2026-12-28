# Design context: Gemini as a pi subagent

This file is the grounding pack for a design task. It records what has already been
**verified by reading the code and running commands on this machine**. Treat every
`file:line` citation as a claim you may re-check; treat anything marked
**UNVERIFIED** as an open risk, not a fact.

Read this whole file before designing. Then read the cited files yourself where a
design decision depends on them.

---

## 1. Goal

Make the local Gemini desktop app usable from pi as a **subagent**: the pi agent
delegates suitable work to Gemini, Gemini does it and returns an outcome, and the pi
agent decides what to do with that outcome.

Concretely, four entry points are required:

1. **Workflow compatibility** — inside a `workflow_bg` script, an `agent(prompt, ...)`
   call must be able to run **Gemini** instead of a pi child, so a fan-out can spawn
   N Gemini agents rather than N pi agents. The role file must stay unchanged.
2. **A slash command** — the user can proactively send a task to Gemini (`/gemini ...`).
3. **Agent discoverability** — a working pi agent knows the tool exists and when to use it.
4. **Model choice per task complexity** — the caller can pick a Gemini model appropriate
   to the job.

**Work pattern:** Gemini is a subagent that does the dirty work and returns the finished
outcome to the main agent. It is not a peer that the main agent converses with at length.

## 2. Capability profile (the routing rule)

This is the single source of truth. The tool description, the skill and any role must all
derive from it, so it is stated once and reused.

**Route to Gemini.** It is a full agent on the Mac, not a text API. Tested items are marked;
the rest are its own account, unverified here.

- **Research and reading** - live web search, source gathering, comparisons, long documents,
  summarising, translation. *Verified: `google:search` returned a result unattended.*
- **Writing** - reports, documents, long-form drafting and editing, brainstorming, naming.
- **Data and documents** - spreadsheets, logs, PDFs, databases, audio, video; charts; PDF
  (including form filling and LaTeX), Word, Excel, PowerPoint, CSV, Markdown.
- **Interactive output** - standalone HTML/React apps, dashboards, calculators, reports.
- **Media** - image generation and editing (*verified: real PNGs, sizes matching its report*),
  music composition, speech synthesis.
- **Google Workspace** - Gmail, Chat, Calendar, Tasks, Keep, Drive, Docs, Sheets, Slides,
  Photos, Contacts, NotebookLM, Maps. *Claimed; not tested, as it would touch live accounts.*
- **This Mac** - shell commands and Python (*verified: real `uname`/`sw_vers` output from an
  unattended slot*), and macOS UI control. *UI control claimed, not tested.*
- **Code review** over the linked folder, read-only.
- **Scheduled and recurring background tasks**, memory, custom skills. *Claimed.*

**Keep on pi** - not because Gemini cannot, but because the work belongs with the session:

- Changes to the repository under work: the code, tests and commits stay on pi, so they stay
  reviewable and the git history stays clean.
- Work needing this conversation's context, or an answer needed immediately.

**Reach limits that are real:**

- A local shell command that needs the network is blocked without **interactive** approval, and
  a background slot has no one to approve it; unattended network work goes through Google's
  search, which needs no approval.
- Filesystem access is the linked folder, usually a **parent** (see §4).
- Task mode has **no system prompt**; all instruction travels in the brief.
- **It can run shell commands as the user.** Delegating to Gemini is delegating to a shell with
  those permissions; the folder grant is a scope hint, not a sandbox.

The boundary to state explicitly is **review and report, never modify** the repository - a code
review is a report, not a patch.

## 3. Verified facts: the pi side

### 3.1 Workflow children: what they inherit, and how a role gives them a tool

- A child is spawned with `--no-extensions` plus only the resolved child extensions
  (`runner.ts:189-190`), so it does **not** inherit the main session's extensions.
- A role may load extensions: `runner.ts:209` pushes `-e <path>` for each entry in the
  role's `extensions:` front matter; `resolveRoleExtension` (`roles.ts:49`) expands `~` and
  resolves relative paths against the agent dir.
- A role may allow tools: `runner.ts:198-204` pushes `--tools <list>` and force-adds the
  structured-output tool when the call has a schema.
- **Skills need no wiring at all.** `resolveChildResources` returns `skills: []` always
  (`allowlist.ts:124-153`), and the runner passes no `--no-skills`, so pi's normal skill
  discovery applies to children - including the Agent Skills location `~/.agents/skills/`
  (`docs/skills.md:61`). A skill placed there is discovered by the main session **and** by
  every workflow child.
- Do **not** use `children.json` for either purpose: it is read from inside the package
  (`allowlist.ts:118`) and is lost on package update.
- Role files live in `<agentDir>/subagents/*.md` (front matter + body, read fresh on every
  call; `roles.ts:3`). The main agent sees only name + description (`roles.ts:131`), so a new
  role costs about one line of context. A role's `model`/`effort` are applied as defaults
  when the call omits them (`withRolesPreamble`, `roles.ts`).

### 3.2 The pi extension API

- `pi.registerTool(defineTool({ name, description, parameters: Type.Object({...}), exposure, execute }))`
  (`examples/extensions/hello.ts`).
- `execute(toolCallId, params, signal, onUpdate, ctx)` - `signal` cancels, `onUpdate`
  streams progress (`docs/extensions.md:1611-1618`).
- **No documented tool timeout** in `settings.md` or `extensions.md`; UNVERIFIED that none
  exists in practice. The user's `settings.json` sets none.
- `pi.registerCommand(name, { description, getArgumentCompletions, handler(args, ctx) })`.
- `pi.registerToolRenderer(resolver)` for custom result rendering.
- Tool exposure (`docs/extensions.md`, "Tool Exposure"): `direct` (default; declared while
  active), `model-only`, `codemode` (callable, not declared), `deferred` (found by
  `tool_search`), `hidden`.
- Events include `tool_call`, `tool_result`, `session_start`, `agent_settled`. Context
  helpers include `ctx.ui.notify`, `ctx.cwd`, `ctx.hasUI`.

**Obsolete from revision 1:** the `PI_BIN` child-binary seam and the child RPC event
contract. Revision 2 uses a **tool**, not a child, so neither is needed. See the design
document's section 14.

### 3.3 Role files

`packages/workflow-bg/extensions/workflow-bg/roles.ts:3` — *"Role files live in
`<agentDir>/subagents/*.md` (front matter + body, like skills) and are read fresh on
every call, so edits apply without `/reload`."*

- Front matter: `name` (must equal the file name), `description`, optional `model`,
  `effort`, `tools` (comma-separated), `extensions` (comma-separated). Unknown keys are ignored.
- Body → written to `role.md` → passed as `--append-system-prompt`.
- The **main agent sees only `name` + `description`** (`buildRolesCatalog`, `roles.ts:131`),
  so a new role costs about one line of context.
- A role's `model`/`effort` are applied as **defaults** when the call site omits them
  (`withRolesPreamble` in `roles.ts`: `if (rest.model === undefined && known.model !== undefined) rest.model = known.model;`).
- Roles are independent of `flavors.json`; an unknown role in a script throws a clear error.

Existing roles: `code-search`, `coder`, `reviewer`, `test-drafter`, `test-runner`, `tester`.

### 3.4 Measured context costs (real live pi sessions, one "hi" turn each)

Measured by pointing `--agent-dir` at throwaway config dirs. Baseline included the user's
four pre-existing `~/.agents/skills/` entries, so absolute numbers are ~4.3 KB higher
than a truly bare session; the deltas are the meaningful part.

| Configuration | Context after turn 1 | Delta |
|---|---|---|
| clean baseline | 2 727 | — |
| + 2 skills (front matter only) | 2 938 | +211 |
| + MCP only (`codemode` exposure, default) | 3 344 | +617 |
| + MCP + skills | 3 551 | +824 |
| + MCP + skills, `gemini-app` forced `direct` | 4 522 | +1 795 |

Raw schema sizes (measured with tiktoken on the actual `tools/list` JSON, identical tool
names and params either side): `gemini-app` 848 tokens, `colab-mcp` 2 177 tokens.

Two conclusions that shape the design:

- pi's **default `codemode` exposure keeps MCP tool schemas entirely out of context**;
  the ~3 000-token figure applies only to `direct` exposure or to non-pi hosts.
- One compact `direct` tool is affordable; several large ones are not.

## 4. Verified facts: the GeminiDock side

### 4.1 What the human must do once (already done on this machine)

1. Install and sign in to `/Applications/Gemini.app`.
2. **Add the parent folder** in Gemini.app → Settings → Tasks → Connected Folders.
   `docs/setup.md:94`: the app stores it as an **HMAC-signed security-scoped bookmark**
   in `~/Library/Preferences/com.google.GeminiMacOS.plist`, and *"外部进程无法伪造"* — an
   external process cannot forge it. No script can add it.
3. Grant macOS Accessibility to the host app and `gemini-ax-helper`.

Everything else is automated: **GeminiDock creates the conversations and tasks itself.**
No manual chat creation. `prepare-pool` genuinely creates conversations — it calls
`prepare-pool-slot` per slot (`gemini-app-run:2299`), which opens a new task-mode chat,
sends an init prompt, and records the `conv_id`; it returns exit 13 if it could not create
all requested slots. Dispatch reuses an idle pooled conversation; with no pool it
"auto-discovers idle historical conversations mounted on a parent directory"
(`gemini-app-run:2196`), and `--allow-folder-menu` can create a slot on demand (opt-in,
because it may pop a window). Pool slots are real conversations in the user's Gemini
sidebar and accumulate; the reuse engine deliberately refuses to touch the user's own
normal chats.

### 4.2 CLI surface

`gemini-app-run` is installed at `~/.local/share/geminidock/gemini-app-run`, symlinked as
`~/.local/bin/gemini-app-run` and `~/.local/bin/geminidock`.

Subcommands: `status`, `check`, `dump`, `resolve-mount`, `connect-folder`, `setup-roots`,
`prepare-pool`, `pool-status`, `pool-free`, `dismiss-backup-prompt`, `conv-health`,
`conv-activity`, `rename-conv`, `read-model`.

Main flags: `--dir`, `--brief`, `--model`, `--conv-id`, `--timeout` (minutes, default 15),
`--poll`, `--allow-folder-menu`, `--quality-gate`, `--count`, `--all`, `--json`.

Documented exit codes (`docs/reference.md`): `0` success (stdout's last line is the
absolute `result.md` path), `2` bad args, `10` no Accessibility, `11` Gemini.app
unavailable, `12` session/task-mode error, `13` folder not linked **or** no free slot,
`16` conversation stopped without `DONE`, `17` waiting for human confirmation timed out,
`124` overall timeout, `130` interrupted.

`read-model --json` emits only `model_tier` and `model_readable`
(`ax_helper.swift:4793-4816`), **not** `available_models` - that field exists on `JSONResult`
(`:110`) but is populated only by a dispatch that attempts a model switch (`:3576`, `:4147`).
So model names are **not discoverable at runtime**: pass a name you already know, or omit
`--model` to use the app default. Only `Neon` / `Hydrogen` appear in docs as examples.

### 4.3 The brief ↔ parser contract (critical)

`gemini-app-run` machine-checks `result.md` (`check_result_quality`, around line 1373) and
parses the brief. The brief the harness writes **must** ask for exactly this shape or
every result fails the gate:

- first non-empty line matches `^(?:[#>*\-\s]*)状态\s*[:：]\s*(ok|partial|blocked|完成|部分完成|停下|关卡|没做成)\b`
  (an English alternative `Status:` is also accepted)
- `QUALITY_REQUIRED_SECTIONS = ("结果", "改动", "验证", "没做完", "要我接手")` — each must
  appear as a heading or bold label
- the brief's acceptance heading is read as `^##\s*(?:怎么算过|验收标准|验收|Acceptance criteria|Acceptance|How it is judged)\s*$`
- the `验证` / `Verification` section boundary is delimited by `没做完|要我接手|Unfinished|Handover`
- the final non-empty line must be `DONE`

This contract was pinned by a test in the i18n work (`test_quality_gate_accepts_english_and_chinese_results`),
so both languages are accepted.

### 4.4 Conversation identity markers (do not break these)

`ax_helper.swift` `conversationMatchesMountDir` recognises its own automation conversations
by text in the conversation body: `".gemini-task/"`, `"The project working directory is "`,
`"[gapp-pool]"`, `"absolute path "`. `build_prompt` in `gemini-app-run` emits
`"The project working directory is {rel} (absolute path {abs}); …"`. The two sides must
stay in step — there is a test asserting this (`test_prompt_contains_ax_identity_markers`).

### 4.5 Concurrency: dispatch is serialized

- `dispatch.lock` is a *"two-level priority + FCFS queue lock, still mutually exclusive on
  dispatch.lock"* (`gemini-app-run:1043`).
- *"Overall dispatch-phase bound of 8 minutes (480s); if no conv_id by then, release the
  lock and exit 13"* (`:192`).
- `pool_all_busy` retries with backoff (`:95`), then exit 13 with a message telling the
  user to run `prepare-pool`.

Consequence for the plan: a fan-out is a **queued** fan-out — N sends in sequence, then as
much concurrency as one GUI app provides. Slots must be provisioned.

### 4.6 The existing MCP server (for reference, not necessarily to use)

`mcp_server.py` exposes `dispatch` / `followup` / `status`. It spawns the CLI with
`start_new_session=True` (`mcp_server.py:303-310`) and waits at most 145 s (cap 165 s)
before returning `running` with a `task_id`, precisely to avoid the client's 3-minute RPC
timeout. The CLI itself **blocks** until `DONE` or `--timeout`. The MCP is therefore a
wrapper plus three things the CLI lacks: non-blocking handoff, concurrent `status` on one
connection, and structured JSON results.

## 5. Isolation requirement

**Gemini-generated content must never be committed directly.** The main agent decides what
to keep.

The output path already exists: `create_task_dir` (`gemini-app-run:1210`) writes everything
under `<project>/.gemini-task/<task_id>/` — `brief.md`, `result.md`, and any other artefacts.

Three changes make this a guarantee:

1. **Un-committable without touching the repo.** Add `.gemini-task/` to
   `<repo>/.git/info/exclude` — per-clone and untracked, so the harness never modifies a
   repo's tracked files. (GeminiDock's own `.gitignore` already lists `.gemini-task/`.)
2. **Brief contract: output only there.** The brief must instruct Gemini to write every
   deliverable into its task directory and nowhere else in the repo.
3. **The main agent promotes deliberately.** Gemini's files are inputs; the main agent
   reads them and does the copy/edit/commit itself.

Rule to design to: **Gemini writes, the main agent commits.**

## 6. Constraints

- **Do not patch `workflow-bg` or any installed package.** Gemini is a pi **tool**; a role
  file gives a workflow child access to it, and a skill in `~/.agents/skills/` needs no
  wiring. Artifacts must live out-of-tree so they survive package updates.
- Follow the harness rules in `~/.pi/agent/AGENTS.md`, and the `coding-principles`,
  `test-writing` and `test-running` skills. Read them before proposing code.
- Source files are ASCII-only except where the data requires otherwise (Chinese UI labels
  and the `result.md` markers genuinely require it). All new prose is English.
- Do not break existing GeminiDock behaviour; the repo's test suite (113 + 21 tests) must
  keep passing.
- Do not require Accessibility or a live Gemini.app for the normal test run; gate any live
  dispatch behind an explicit flag.

## 7. Deliverable

Write the design to `docs/design-pi-subagent.md` in this worktree, and include:

1. **Goals / non-goals**, and the capability profile from §2 restated as the normative
   routing rule.
2. **Architecture** — the components, their responsibilities, and the seams between them.
   Justify why the seams are where they are.
3. **Interfaces** — the core module's functions with signatures and failure modes; the
   extension's tool schema; the CLI's `--json` contract.
4. **The brief template**, with the §4.3 parser contract satisfied, and a test that pins it.
5. **Isolation design** per §5.
6. **Model selection** per §4.2 (runtime discovery, tier mapping, validation, fallback).
7. **Error handling** — a table mapping every exit code to adapter behaviour.
8. **Concurrency** — what a fan-out actually does, and what must be provisioned.
9. **Context budget** — the always-on cost of each artifact, with the reasoning.
10. **File layout** — exact paths for every new artifact.
11. **Per-phase implementation plan** — for each phase: the deliverable, the acceptance
    check, the risks, and what is deliberately deferred. Phase 0 must de-risk the one
    UNVERIFIED item in §3.2.
12. **Test plan** — unit, integration and E2E, with what each proves and how it can fail.
13. **Open questions and trade-offs** — each with your recommendation and the cost of being wrong.

Cite `file:line` evidence for every factual claim about the existing system. Mark anything
you could not verify as UNVERIFIED rather than asserting it.

## 8. Process

A separate challenger agent will review this document point by point, re-check your
citations against the real files, and challenge ambiguous terms and unstated assumptions.
It will return findings and a convergence verdict. You will then either revise the
document or defend the point with a fuller explanation or the trade-off. This repeats for
at most five rounds. Aim to converge honestly: an unexamined claim is a liability, and a
defended claim backed by evidence is a contribution.
