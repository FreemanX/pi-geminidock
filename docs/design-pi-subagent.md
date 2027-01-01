# Design: Gemini as a pi tool

Revision 2. Supersedes the shim-based revision: Gemini is **not** a workflow subagent and
there is **no `PI_BIN` shim**. Gemini is an agent-powered **tool** that the pi agent calls,
exactly like `bash` or `read`. This removes the only unverified component (the child RPC
event contract) and needs **no change to the orchestration harness**.

Every factual claim about the existing system carries a `file:line` citation and was
re-checked against the code. Anything not verified is marked UNVERIFIED.

---

## 1. Goals, non-goals and the routing rule

### 1.1 Goal

Let the pi agent delegate suitable work to the local Gemini desktop app through a single
tool, receive the outcome, and decide what to do with it.

Four requirements:

1. **Interactive use** — the agent can call the tool; the user can invoke `/gemini`.
2. **Workflow use** — a `workflow_bg` step can delegate to Gemini, with **no harness
   change**.
3. **Discoverability** — the agent knows the tool exists and when to reach for it.
4. **Model choice per task complexity** — the caller picks a Gemini model appropriate to the job.

**Work pattern:** Gemini does the dirty work and returns the outcome. It is not a peer the
agent converses with; one call in, one result out.

### 1.2 Non-goals

- Making Gemini a coding agent. It is bad at code edits, and worse at anything needing a
  terminal.
- Replacing pi as the agent. pi stays the agent; Gemini is a tool it wields.
- Changing `workflow-bg`, `gemini-app-run`, or any existing role file.

### 1.3 Capability profile — the normative routing rule

**Route to Gemini.** It is a full agent on this Mac, not a text API. Tested capabilities are
marked; the rest are its own account and are not verified here.

- **Research and reading** — live web search, source gathering, comparisons, long documents,
  summarising, translation. *Verified: `google:search` returned a result unattended.*
- **Writing** — reports, documents, long-form drafting and editing, brainstorming, naming.
- **Data and documents** — spreadsheets, logs, PDFs, databases, audio, video; charts; PDF
  (including form filling and LaTeX), Word, Excel, PowerPoint, CSV, Markdown.
- **Interactive output** — standalone HTML/React apps, dashboards, calculators, reports.
- **Media** — image generation and editing (*verified: real 864x1152 and 1344x756 PNGs, sizes
  matching what Gemini reported*), music composition, speech synthesis.
- **Google Workspace** — Gmail, Chat, Calendar, Tasks, Keep, Drive, Docs, Sheets, Slides,
  Photos, Contacts, NotebookLM, Maps. *Claimed; not tested, as it would touch live accounts.*
- **This Mac** — shell commands and Python (*verified: returned real `uname` and `sw_vers`
  output*), and macOS UI control: clicking, typing, screenshots. *UI control claimed, not tested.*
- **Code review** over the linked folder, read-only.
- **Scheduled and recurring background tasks**, memory, custom skills. *Claimed.*

**Keep on pi** — not because Gemini cannot, but because the work belongs with the session:

- Changes to the repository under work, unless `edits: true` is passed for a scoped coding
  task. By default delegations are read-only; even with `edits: true`, review the diff on pi
  and never let Gemini push (§5).
- Work that needs this conversation's context, or an answer needed immediately.

**Reach limits that are real:**

- A local shell command that needs the network — a direct `curl`, a package download — is
  blocked without **interactive** approval, and a background slot has no one to approve it.
  Unattended network work goes through Google's own search, which needs no approval.
- Filesystem access is the linked folder, which is usually a **parent** (§5.4).
- Task mode has **no system prompt**; all instruction travels in the brief.
- The tool is **slow** — up to `--timeout` minutes (default 15). Callers must not treat it as
  a fast API.
- **It can run shell commands as you.** That is the security consequence, and it is why §5.4
  is not a footnote.

The boundary the skill states: **read-only by default; scoped edits only with `edits: true`**
(Gemini may commit on a working branch when asked, and never pushes).

---

## 2. Architecture

```
        pi agent  (main session, or a workflow child)
            |  calls the tool
            v
   gemini tool  (pi extension, ~/.pi/agent/extensions/gemini-dock)
            |  spawns
            v
   pi-gemini  (CLI over gemini_core.py)
            |  spawns
            v
   gemini-app-run  ->  Gemini.app Task mode
```

**One core, two thin callers.** The core (`gemini_core.py`) owns brief assembly, dispatch,
exit-code mapping, model selection and the isolation hook. It is called by the `pi-gemini`
CLI. The CLI is called by the pi extension's tool. Nothing else duplicates that logic.

### 2.1 Components

| Component | Responsibility | Lives in |
|---|---|---|
| `gemini_core.py` | brief, dispatch, parse, classify, model, isolation | `pi-subagent/` |
| `pi-gemini` | CLI wrapper; `run --json`, `isolate`, `status` | `pi-subagent/` |
| `brief_template.md` | the brief text, single source | `pi-subagent/` |
| `gemini-dock` extension | registers the `gemini` tool, `/gemini` and `/gemini-team` | `pi-subagent/extensions/` |
| `gemini` skill | the discipline: when to use, when not, limits | `pi-subagent/skills/gemini/` (installed to `~/.pi/agent/skills/gemini/`) |
| `gemini-team` skill | general orchestration skill: pi drives four Gemini roles; role prompts in `roles/` | `pi-subagent/skills/gemini-team/` (installed to `~/.pi/agent/skills/gemini-team/`) |
| `gemini` role | gives a workflow child the tool | `<agentDir>/subagents/` |

### 2.2 Why the seams are here

- **Core vs extension.** The extension is TypeScript running inside pi; the core is a Python
  process boundary. Putting the logic in the core means it is testable without pi, and the
  same logic could later serve another host. The extension stays thin: spawn, map, stream.
- **Skill vs tool description.** See §10. The tool description is always-on context; the
  skill body is read on demand. The discipline is long and situational, so it belongs in
  the skill.
- **No shim.** The previous revision needed a shim because the workflow runner spawns
  *children* and only a binary speaking pi's RPC protocol could be substituted
  (`runtime/rpc-agent.ts:175`, `PI_BIN`). Using a **tool** instead of a child removes that
  need entirely.

### 2.3 Workflow integration, with no harness change

A workflow child is spawned with `--no-extensions` plus only the resolved child extensions
(`runner.ts:189-190`), so it does **not** inherit the main session's extensions. Two facts
make the tool reachable without editing the package:

- A role may load extensions: `runner.ts:209` pushes `-e <path>` for each entry in the
  role's `extensions:` front matter, with `~` expanded and relative paths resolved against
  the agent dir (`resolveRoleExtension`, `roles.ts:49`).
- A role may allow tools: `runner.ts:198-204` pushes `--tools <list>`, and force-adds the
  structured-output tool when the call has a schema.

So a role file gives a child the tool:

```yaml
---
name: gemini
description: Delegate research, writing, brainstorming, log analysis or read-only code review to the local Gemini.app agent and return its outcome.
tools: read,bash,gemini
extensions: ~/.pi/agent/extensions/gemini-dock/index.ts
---
```

**The skill needs no wiring at all.** `resolveChildResources` returns `skills: []` — always
empty (`allowlist.ts:124-153`) — and the runner passes no `--no-skills` to the child, so
pi's normal skill discovery applies to children. The skill lives in pi's own user skills
directory, `<agentDir>/skills/`; the Agent Skills location `~/.agents/skills/`
(`docs/skills.md:59-61`) is an additional place it would also be found. A skill in either
is discovered by the main session **and** by every workflow child. Verified at both
locations: a workflow child with the `gemini` role lists the skill, naming the path that
holds it.

Put it in pi's own directory, not both — a duplicate name is a collision, and discovery
keeps the first and warns (`docs/skills.md:85`).

Do **not** use `children.json` for either: it is read from inside the package
(`allowlist.ts:118`) and is lost on update.

---

## 3. Interfaces

### 3.1 Core (`gemini_core.py`)

```python
def ensure_isolation(project_dir: Path, *, tracked: bool = False) -> IsolationResult   # §5
def build_brief(spec: TaskSpec) -> str                            # §4
def run(spec: TaskSpec, *, timeout_min: int, on_progress=None) -> Outcome
def parse_result(result_path: Path, brief_path: Path, project_dir: Path) -> tuple[bool, list[str]]
def classify_exit(code: int, stderr: str, task_dir: Path | None) -> Outcome
def select_model(model: str | None) -> str                        # §6
```

```python
@dataclass
class TaskSpec:
    task: str                     # required: the goal
    project_dir: Path             # required: a linked folder
    deliverable: str = ""         # how the work is judged; becomes the acceptance section
    paths: list[str] = ()         # allowed paths; stated in the brief as the allowlist
    instructions: str = ""        # role body / extra constraints
    model: str | None = None
    session_id: str = ""          # the pi session; its chats are kept per session (§3.4)
    new_chat: bool = False        # open a fresh chat instead of continuing the session's
    chat: str = ""                # continue this specific chat id of the session
    edits: bool = False           # allow scoped edits in project_dir (read-only by default)

@dataclass
class Outcome:
    status: str                   # done | partial | blocked | running | error
    task_id: str = ""
    conv_id: str = ""
    result_path: Path | None = None
    result: str = ""              # the text of result.md
    exit_code: int = 0
    message: str = ""             # human-readable, adapter-ready
    retryable: bool = False
    isolation: IsolationResult | None = None
    chat_action: str = ""         # "new" | "reused" | "" (no session chat)
```

`run` never raises for a Gemini-side failure; it returns an `Outcome` whose `status` and
`message` come from `classify_exit`. It raises only for programmer error (missing required
field).

**As built, `ensure_isolation` takes one keyword-only argument** — `tracked=False`, needed by
the `pi-gemini isolate --tracked` surface (§3.2, §5.1). The frozen one-argument call is
unchanged, so a caller that ignores the flag is unaffected.

### 3.2 CLI (`pi-gemini`)

```
pi-gemini run    --dir <project> --task <text> [--deliverable <text>] [--path <p>]...
                 [--instructions <text>] [--model <name>] [--timeout-min N]
                 [--session-id <id>] [--new-chat] [--chat <id>] [--edits] [--json]
pi-gemini isolate --dir <project> [--tracked] [--json]
pi-gemini status [--task-id <id>] [--all] [--json]
```

`run --json` prints one JSON object: the `Outcome` fields. Exit code mirrors
`gemini-app-run`'s for scripting, but the JSON is the contract the extension reads. The
extension must not parse prose.

### 3.3 Tool schema

```ts
parameters: Type.Object({
  task:        Type.String({ description: "The goal. A brief, not a one-line query: Gemini is an agent that plans and reads files." }),
  deliverable: Type.Optional(Type.String({ description: "What the finished work must contain, and how it will be judged." })),
  paths:       Type.Optional(Type.Array(Type.String(), { description: "Paths Gemini may read. Everything else is out of bounds." })),
  model:       Type.Optional(Type.String({ description: "default, or a Gemini model name." })),
  new_chat:    Type.Optional(Type.Boolean({ description: "Start a new Gemini chat for a new task instead of continuing this session's chat." })),
  chat:        Type.Optional(Type.String({ description: "Continue this chat id (one of this session's chats) instead of the most recent free one." })),
  edits:       Type.Optional(Type.Boolean({ description: "Let Gemini change files in the project. Default: it leaves them alone." })),
  background:  Type.Optional(Type.Boolean({ description: "Return as soon as the task is dispatched and deliver the outcome later as a follow-up message. Default: false (wait for completion)." })),
})
```

**Why these eight parameters.** Gemini is an *agent*, not a search API: a one-line `task`
wastes a multi-minute autonomous run and returns something shallow. The schema pushes the
caller toward a brief. `paths` carries the isolation allowlist structurally (§5),
`deliverable` becomes the brief's acceptance section parsed by the quality gate (§4),
`new_chat`/`chat` address per-session chats (§3.4), `edits` opts into scoped project edits,
and `background` switches from blocking progress streaming to non-blocking follow-up delivery
(§8.2). There is still no `action`/`status` polling parameter.

**`dir` comes from the tool context, not the schema.** The parameters are frozen and none of
them is a directory: the project is `ctx.cwd`, which is also the folder whose link
confines Gemini's filesystem access. A caller that needs a different project must be running
there. Adding `dir` later is a schema change, so it is deliberately not there now.

**`/gemini-team` forwards a user turn too.** The `gemini-team` skill (`pi-subagent/skills/gemini-team/`)
is an orchestration skill; the command sends `/skill:gemini-team` with prompt expansion and
states that the user deliberately asked for the team workflow. The role prompts live in
`roles/` beside the skill; the pi agent forwards them to Gemini in the task prompt.

**`/gemini` forwards a user turn.** A command handler has no tool context and no abort
signal, so `/gemini <task>` sends a user message telling the agent to call the tool. The
agent writes the brief, and the call keeps the tool's progress and abort behaviour. Calling
the CLI directly from the handler would duplicate the tool's logic and lose both. The
message is sent as `/skill:gemini ...` with `expandPromptTemplates: true`, so the turn
starts with the skill body already in context: the agent reads the discipline before it
writes the brief.

### 3.4 Session chats

Each pi session owns its own Gemini chats, up to **4 running at the same time**, so context
carries over within a session, parallel calls fan out across chats, and nothing leaks
across sessions.

- The extension passes `ctx.sessionManager.getSessionId()` as `--session-id`.
- `gemini_core` keeps `<state-dir>/pi_sessions.json` (`{"sessions": {session_id: {"chats":
  [{conv_id, updated, busy_pid}, ...]}}}`), most recent first, 8 chats remembered,
  written atomically under an `flock` on `pi_sessions.lock` (parallel `pi-gemini`
  processes of one session share the store).
- Choosing a chat: without `new_chat`, the most recently used chat that is not busy is
  continued with `--conv-id`; when none is free the call opens a new chat with `--new-chat`,
  as long as fewer than 4 chats of the session are running. With 4 running it waits for a
  slot (10 s polls, up to five minutes), then reports exit 18.
- `busy_pid` is this module's own concurrency signal: a dispatch marks its chat busy for
  the whole task (a new chat reserves a pending slot before its conv id is known), and
  clears it in a `finally`. A dead pid is ignored, so a killed process never blocks a slot.
- `chat` (`--chat <id>`) routes to `_named_chat_dispatch`: it claims that specific chat of
  the session while enforcing the same 4-chat concurrency cap (waiting for a free slot or for
  the named chat to finish before returning exit 18). `_validate_spec` rejects setting `chat`
  and `new_chat` together and requires `session_id` whenever `chat` is set.
- `new_chat: true` always opens a new chat (subject to the same slot cap) and puts it at
  the front of the session's list; the older chats stay in the list for reuse.
- A chat that is gone (exit 18, "was not found or is unavailable") is forgotten and the
  call picks the next chat or opens a new one. A chat that is still finishing its last
  turn (exit 18, "is still running") is waited for (10 s polls, up to three minutes) when
  no sibling dispatch is running; a parallel call moves on to another chat instead.
- `--new-chat` in `gemini-app-run` sets `force_new_conv` and passes `--new-chat` to the
  helper, which skips the reuse scan and opens the chat through the folder menu. This is
  what removes the slow reuse scan (up to 15 sidebar candidates, ~55-60 s) that a pool
  dispatch with no free slot used to pay on a first run.
- Without a session id (`pi-gemini run` by hand) neither flag is passed and the old pool
  dispatch applies.

---

## 4. Brief template and the parser contract

### 4.1 The contract the template must satisfy

`check_result_quality` (`gemini-app-run:1406`) machine-checks `result.md`:

- first non-empty line matches
  `^(?:[#>*\-\s]*)(?:状态|Status)\s*[:：]\s*(ok|partial|blocked|完成|部分完成|停下|关卡|没做成)\b`
  with `re.IGNORECASE` (`check_result_quality`, `:1417`);
- each of `QUALITY_REQUIRED_SECTIONS` = 结果/Result, 改动/Changes, 验证/Verification,
  没做完/Unfinished, 要我接手/Handover must appear as a heading or bold label (`:247`, `:1419-1424`);
- the brief's acceptance heading is read as
  `^##\s*(?:怎么算过|验收标准|验收|Acceptance criteria|Acceptance|How it is judged)\s*$` (`:1433`);
- **every backticked filename in that acceptance section must exist under `project_dir`**,
  except `brief.md` and `result.md` (`:1436-1446`);
- if the acceptance text matches `测试|单测|pytest|test|通过|pass|passes|passed`
  (case-insensitive), the Verification body must contain a digit (`:1447-1451`);
- the Verification body is delimited by `没做完|要我接手|Unfinished|Handover` (`:1448`);
- the last non-empty line of `result.md` must be `DONE` (`check_result_done`, `:1331`).

English alternatives are accepted, so the template is English-only. The gate is enabled by
`--quality-gate` or automatically when the brief contains the literal
`Status: ok|partial|blocked` (`_should_enable_quality_gate`, `:1403`); the design passes `--quality-gate` explicitly.

Two checks are easy to trip by wording: an acceptance bullet that names a file makes that
file **mandatory**, and a bullet containing the word "test" makes a **number** mandatory in
Verification.

### 4.2 The template (`pi-subagent/brief_template.md`)

Placeholders are `<...>`. `build_brief` fills `<acceptance>` from `TaskSpec.deliverable`;
when empty it uses the safe default lines below, which name no file and no test keyword.

```
<task>

A few ground rules, so this stays safe:

- Stay inside <project_dir>, and keep to <paths>. If you need something outside
  those, tell me rather than going to read it.
- <file_rule>
- If a step looks destructive or hard to undo, stop and tell me instead of doing it.
- Your environment may lack a command, CLI or permission. If you cannot run something you
  need, or you hit a hard blocker (missing permission, locked file, missing tool), stop and
  report the exact command you need run and what output you need back, or the blocker
  itself, in your result. The orchestrator can run it and send the result back.

<instructions>
## How it is judged
<acceptance>

Write your answer to result.md, in this task's folder (the one holding this
brief), in exactly this shape:

Status: ok|partial|blocked
## Result
## Changes
## Verification
## Unfinished
## Handover

Make DONE the last line of result.md.
```

Default `<acceptance>`:

```
- The result file has the shape above, and its last line is DONE.
- Anything you claim is backed by a file in the project.
- The Verification section says what you actually checked, and gives a number.
```

**The brief opens with the task itself** - no fixed header, no `## Task` label - and the prose
is written as a note to a person, because Gemini here is set up as a personal assistant and the
brief is the only instruction it gets. `build_brief` collapses any run of blank lines that an
empty placeholder leaves, and a test pins the opening (`brief starts with the task, not a
header`). The calling agent supplies `task`, so the skill carries the same guidance for the
words it writes.

The template deliberately does **not** emit `[方案]` or `[重]`: those markers do not select
a model (§6.1).

### 4.3 The test that pins it

`test_brief_template_passes_quality_gate`: load `gemini_core`, build a brief from a sample
`TaskSpec`, render a synthetic `result.md` following the template, and run it through the
**real** `check_result_quality` imported by path (the pattern of
`test_quality_gate_accepts_english_and_chinese_results`, `test_gemini_app_run.py:4635`).
Assert `(True, [])` for the default acceptance and for an acceptance naming a real file.

Verified independently during design review: 10/10 as specified — passes both positives;
fails for a dropped section, a bad status line, a missing acceptance file, and a test
keyword without a digit; `check_result_done` covers the `DONE` line separately.

---

## 5. Isolation

**Gemini-generated content is never committed directly.** The main agent decides.

Output already lands under `<project>/.gemini-task/<task_id>/` (`create_task_dir`,
`gemini-app-run:1237`). Three things make that a guarantee:

### 5.1 The atomic hook — `ensure_isolation(project_dir)`

Called by `run()` before every dispatch, and exposed as `pi-gemini isolate`. Idempotent:
a no-op when already done.

1. `mkdir -p <project>/.gemini-task` — **first**, because the ignore rule is a
   directory-only pattern and must match a path that exists.
2. Repo root: `git -C <project> rev-parse --show-toplevel`. Not a repo, or no git →
   directory created, ignore step skipped, never fail the dispatch.
3. **Idempotency test: `git check-ignore -q .gemini-task/`** — *with the trailing slash*.
4. Already ignored → return `changed: false`.
5. Otherwise append the entry to `$(git -C <project> rev-parse --git-common-dir)/info/exclude`.
6. Return `{dir, repo, ignored_before, changed, method}`.

**The trap, verified on this machine.** The rule is `.gemini-task/` — a *directory-only*
pattern. Against an absent path, `git check-ignore` disagrees with itself:

```
.git/info/exclude contains ".gemini-task/"      # the rule IS present
git check-ignore -q .gemini-task     -> exit 1  # "not ignored"  <-- WRONG
git check-ignore -q .gemini-task/    -> exit 0  # correct
after mkdir .gemini-task:
git check-ignore -q .gemini-task     -> exit 0  # correct
```

So a naive check reports "not ignored" for a path that is ignored, and the hook appends a
duplicate on every invocation. Creating the directory first **and** always checking with a
trailing slash both fix it; do both.

**Atomicity.**

- *Visibility*: append with a single `os.open(..., O_WRONLY|O_APPEND|O_CREAT)` and one small
  `write()`. On POSIX an `O_APPEND` write is atomic with respect to the file offset, so a
  reader never sees a half-line and two racing invocations cannot interleave a partial
  entry. Both write identical content, so the worst case is a duplicated comment, not
  corruption.
- *Check-and-act*: for strict TOCTOU-free behaviour, `flock` a lock file around steps 3–5.
  Not required for a benign idempotent append; state the choice, do not imply it is airtight.

Use `--git-common-dir`, not `.git`: in a worktree `.git` is a file. Verified — it resolves
to the shared repository git dir, so one exclude is shared across worktrees (accepted).

**`info/exclude` vs `.gitignore`.** Default `info/exclude`: per-clone, untracked, never
modifies a tracked file, needs no commit. Add `--tracked` to append to `.gitignore` instead,
for a repo where the exclusion should be shared with collaborators. Same atomic append, same
idempotency test.

### 5.2 Brief contract

The brief confines output to the task directory and names the allowed paths (§4.2).

### 5.3 The main agent promotes deliberately

Gemini's files are inputs. The main agent reads them and decides what to keep (with
`edits: true`, Gemini may commit on a working branch when asked, and never pushes).
**Gemini writes, the main agent reviews.**

### 5.4 The grant is wider than the project, and it is not a sandbox

The Gemini.app grant is the **linked folder**, and the setup guidance is to link a *parent*
so all children work, so Gemini can read sibling projects. Confirmed on this machine:
`resolve-mount --dir <a project under ~/Projects>` returns `folder_mode: "parent"` with
`mount_dir` set to that parent directory, so a task in one project can read every sibling.

**It is worse than reading.** Gemini runs shell commands as the logged-in user — verified: an
unattended background slot returned real `uname` and `sw_vers` output — and can drive macOS apps
through the UI. The folder grant is therefore a *scope hint for the brief*, not a sandbox: a
task that decided to run `rm -rf ~` would not be stopped by it. Nothing in this design
constrains Gemini beyond its own approval model, and a background slot has no one present to
approve anything.

Four layers reduce the risk:

1. The brief names the allowed paths and asks Gemini to stop and report rather than reach
   outside them (§4.2). This is an instruction to a cooperating agent.
2. The brief tells it to leave the project's own files alone and to put what it produces in the
   task directory (§4.2), so the repository is protected by instruction.
3. The default acceptance asks every claim to be backed by a file in the project, which gives
   the reviewing agent a signal.
4. **A true narrowing exists for the folder**: link the *project* instead of the parent, and
   `resolve-mount --dir <project>` returns `exact` (`docs/setup.md`), so the folder grant is
   exactly that folder. It does **not** narrow shell access. Cost: one Connected-Folder entry
   and one pool per project.

State this plainly in the README and the skill. The honest summary: delegating to Gemini is
delegating to a shell with your permissions, and these layers protect the repository and the
review workflow, not the machine.

---

## 6. Model selection

### 6.1 What is true

- `--model <name>` is passed to the helper's dispatch (`gemini-app-run` `cmd_run`, `:2798-2799`,
  and `:2614-2615` for follow-up) and recorded in task state (`:2466`, `:2494`).
- With no `--model`, `GEMINI_APP_DEFAULT_MODEL` applies, else the current UI model (`:2466`).
- **A `[重]`/`[方案]` brief marker does NOT select a model.** `gemini-app-run` (`:2466-2470`)
  only probes the tier with `read-model` and prints a warning. The effective model is
  `args.model or GEMINI_APP_DEFAULT_MODEL`, and `--model` is appended only when non-empty
  (`:2798-2799`). `ax_helper.swift` (`selectModelIfNeeded`, `:3591-3592`, `:4212-4213`) switches only when a target name is non-empty.
- **Model names are not discoverable.** `read-model` emits only `model_tier` and
  `model_readable` (`ax_helper.swift` `read-model` handler, `:4876-4900`); `available_models` exists on `JSONResult`
  (`:112`) but is populated only by a dispatch that attempts a switch (`:3610`, `:4230`).

### 6.2 The design

`model` is one of:

- absent / `default` — omit `--model`; honour `GEMINI_APP_DEFAULT_MODEL` or the UI model.
- `<Name>` — pass `--model <Name>`; the CLI validates and switches, or fails with the
  switchable list.

No `strong` tier. The previous revision's `[方案]` mechanism was a no-op and has been
removed rather than left promising a selection the CLI does not perform.

**Fallback.** An explicit name is validated at dispatch; on failure the switchable list
comes back in stderr, `classify_exit` surfaces it as a user-action error with
`retryable=False` (retrying the same bad name cannot help).

**Deferred:** a `list-models` subcommand that cycles the "Next Model" menu and returns the
names. It needs Accessibility and has a UI side effect. Until then the caller must already
know a name, so goal 4 is usable but not self-service.

---

## 7. Error handling

Every documented exit code (`docs/reference.md` §2) maps to an `Outcome` (`14` and `15` fall
through to the generic `error` / `retryable=no` handler in `classify_exit`, which surfaces the
last stderr line — including the switchable model list on an unknown `--model`).

| Code | Meaning | `status` | `retryable` | Adapter behaviour |
|---|---|---|---|---|
| 0 | done | `done` | — | read `result_path` |
| 2 | bad args | `error` | no | programmer error; surface it |
| 10 | no Accessibility | `error` | no | tell the user which panes to grant |
| 11 | Gemini.app missing, **or the Mac is locked** | `error` | split | locked → ask them to unlock and retry; else install/start |
| 12 | session/task-mode error | `error` | yes | retry once, then report |
| 13 | **seven distinct causes** | error | mixed | see below |
| 14 | prompt send / model-switch failure | `error` | no | generic fallback; surface stderr (e.g., switchable model list) |
| 15 | helper compile / run error | `error` | no | generic fallback; surface stderr |
| 16 | stalled without `DONE` | `partial` | yes | read the partial `result.md`; offer `--conv-id` continue |
| 17 | human confirmation pending | `blocked` | yes | tell the user a card is waiting in Gemini |
| 18 | the session's chat is busy or gone | `error` | yes | gone → replaced once by a new chat; busy → wait or `new_chat: true` |
| 19 | the session's chat was lost | `error` | yes | `new_chat: true` starts a new chat |
| 124 | overall timeout | `partial` | yes | read the partial result; offer to continue |
| 130 | interrupted | `error` | yes | report cancellation |

**Exit 13 is overloaded** and must be sub-classified, not reported as one thing. It is
emitted for: folder not linked; `pool_all_busy`; **an empty pool** (`ax_helper.swift` `selectReusableMountedConversation`, `:1824` —
a linked parent with no free slot, which dispatch refuses to build because building steals
focus); dispatch-lock timeout (`gemini-app-run`, `:2584`, `:2698`, `:2771`); dispatch-phase
timeout (`:2605`, `:2658`, `:2689`, `:2764`, `:2793`, `:2873`); Gemini.app manually closed
(`:2685`, `:2912`); and a signal before dispatch starts (`:2541-2552`).

The empty pool is the one that bites on a first run, and it recurs: a dispatch consumes its
slot, so a linked parent can be at zero again. Provisioning is therefore not only a fan-out
concern (§8.1) — a fresh linked parent cannot dispatch at all until `prepare-pool` runs.
The pi tool avoids this path entirely: every session chat is opened with `--new-chat`
(§3.4), which skips the reuse scan and does not need a pool slot.

`classify_exit` therefore inspects stderr for the `pool_all_busy` field and the lock/timeout
wording, and reports which cause applies, with the fix in `message`. Never dispatch without
`ensure_isolation` and a `resolve-mount` precheck succeeding.

**Exit 11 is overloaded in the same way**, and the live environment proved it: on this machine
`check` reported Accessibility granted, Gemini.app running and four linked folders, yet a real
password lock makes dispatch return 11. A locked Mac is **retryable** — unlock and the same
call succeeds — so `classify_exit` splits 11 on the helper's lock wording (`password lock`,
`keybag_lock_state`, `screen_locked`, `unlock the screen`) and tells the user to unlock. Only
the non-lock case says install or start the app, and that one is not retryable.

---

## 8. Concurrency and latency

### 8.1 Dispatch is serialized

`dispatch.lock` is a *"two-level priority + FCFS queue lock, still mutually exclusive on
dispatch.lock"* (`gemini-app-run` `fair_lock`, `:1064`), with an 8-minute dispatch-phase bound
(`DISPATCH_TIMEOUT_SEC`, `:193`) and `pool_all_busy` backoff (`DEFAULT_MAX_POOL_BUSY_RETRIES`,
`:96`). So N parallel tool calls are N **queued** dispatches, then
as much concurrency as one GUI app provides.

The tool description and the skill must say so. With session chats (§3.4) a wide fan-out
needs no pool provisioning and no extra argument: parallel calls spread across the session's
chats, up to 4 running at once, and queue behind the dispatch lock for the dispatch phase.

### 8.2 The tool is slow, and that is the design's shape

`execute(toolCallId, params, signal, onUpdate, ctx)` gets a `signal` and `onUpdate` and
there is **no documented tool timeout** in `settings.md` or `extensions.md` (UNVERIFIED that
none exists in practice). Two modes cover both needs:

- **Blocking (default, `background: false`)**: `execute` blocks and streams `onUpdate`
  progress (phase, elapsed, queue state) so the call does not look hung. It honours `signal`:
  on abort, it terminates the CLI's **process group** so a cancelled turn leaves no dispatch
  running.
- **Non-blocking (`background: true`)**: `execute` streams `onUpdate` only during the
  pre-handoff dispatch probe, stops `onUpdate` permanently at handoff, detaches the turn's
  `signal`, and returns immediately with `status: "running"` (and `taskId`/`convId` once
  dispatched). When the CLI finishes, the extension delivers the outcome via `pi.sendMessage`
  (`deliverAs: "followUp"`, `triggerTurn: true`), suppressing delivery on `session_shutdown`
  or cross-session switches. Workflow children must keep `background: false`.
- The tool description states the expected duration, or the agent will retry or give up.

---

## 9. Context budget

| Artifact | Always-on | Basis |
|---|---|---|
| `gemini` tool schema (`direct`, 8 params) | ~240-360 | short description, scalars + one array |
| `gemini` skill frontmatter | ~50-80 | name + description |
| Skill body | 0 | read on demand |
| `gemini` role (workflow children only) | 0 in the main session | a child's cost, per call |
| Core, CLI, brief template | 0 | separate process |

**Measured baseline (at 5 parameters): the tool and `/gemini` added 321 prompt tokens** (3053
with, 2732 without); the schema now has 8 parameters (`chat`, `edits`, `background` added).
Recorded in the README. No `promptGuidelines`: the discipline lives in the skill (§10).

If the measurement is too high, the fallback is `deferred` exposure plus `tool_search`; that
trades discoverability for context.

---

## 10. Instruction architecture

Two artifacts, split by lifetime, with no overlap:

| Artifact | Always-on? | Carries |
|---|---|---|
| Tool `description` | yes | **what the tool is for** (one clause) + how to call it and its args |
| Skill `SKILL.md` | frontmatter only | **the discipline**: when to use, when not, the limits, the session chat, the read-only-by-default boundary, isolation, exit codes, slowness |

The tool description must name the *purpose*, not only the arguments — a description listing
only args makes the tool undiscoverable, because nothing tells the agent when to reach for
it. But it stays short: the routing rule itself is in the skill.

The skill's frontmatter `description` must be trigger-shaped, because that line is what the
model matches against. Its body carries the detail and is read only when the agent decides
to use the tool (or is told to).

**Known failure mode:** the model may fail to load a relevant skill
(`docs/skills.md`: *"A model might fail to load a relevant skill, so use `/skill:name` when
you need to force it"*). Mitigations: a purpose-bearing tool description, a trigger-shaped
skill description (its trigger is in the first 57 characters), the `/gemini` command
expanding `/skill:gemini` into the turn, and documenting `/skill:gemini` as the manual
override.

**Drift guard:** the skill body names the tool and its arguments. A test asserts every
parameter named in the skill's examples exists in the tool's schema, so a schema change
cannot silently stale the skill.

---

## 11. File layout

```
pi-subagent/
  gemini_core.py                 the core (3.1)
  pi-gemini                      CLI wrapper (3.2)
  brief_template.md              the template (4.2)
  extensions/
    index.ts                     registers the tool and /gemini
    package.json                 pi package manifest
  role/
    gemini.md                    the role source (installed to <agentDir>/subagents/)
  skills/
    gemini/
      SKILL.md                   the skill source (installed to ~/.pi/agent/skills/gemini/)
    gemini-team/
      SKILL.md                   the orchestration skill (installed to ~/.pi/agent/skills/gemini-team/)
      roles/
        consultant.md            role prompts forwarded to Gemini as user prompts
        executor.md
        challenger.md
        verifier.md
  README.md                      install, usage, the security caveat, pool provisioning
  tests/
    fake-bin/pi-gemini           fake CLI for extension harness tests
    test_brief_template.py
    test_gemini_core.py
    test_gemini_core_run.py
    test_isolation.py
    test_cli_contract.py
    test_extension_harness.mjs   extension mapping, background handoff, drift guard, skill frontmatter

~/.pi/agent/skills/gemini/SKILL.md  installed skill (discovered by main session AND children)
~/.pi/agent/skills/gemini-team/     installed team skill and role prompts (any pi session)
<agentDir>/subagents/gemini.md      installed role (workflow children)
```

Install (out-of-tree, mirroring the existing pattern):

- `~/.local/share/geminidock/pi-subagent/` — a copy, like `install.sh` does for the core
  (`install.sh:8`).
- `~/.local/bin/pi-gemini` — symlink into the installed copy (`install.sh:248` pattern).
- The extension: `~/.pi/agent/extensions/gemini-dock` (or a pi package).
- The skill: `~/.pi/agent/skills/gemini/SKILL.md` — pi's own user skills directory
  (`<agentDir>/skills/`), not the Agent Skills location.
- The role: `<agentDir>/subagents/gemini.md`.

No file outside `pi-subagent/` in the repository is modified.

---

## 12. Per-phase implementation plan

### Phase 1 — core, brief, CLI, isolation

- **Deliverable:** `gemini_core.py`, `brief_template.md`, `pi-gemini` (`run`/`isolate`/`status`).
- **Acceptance:** the brief passes the real `check_result_quality` (§4.3); `ensure_isolation`
  is idempotent, correct on the trailing-slash trap, no-ops when already ignored, and skips
  a non-repo; `classify_exit` returns the §7 row for every documented code including the seven
  exit-13 causes; `select_model` passes an explicit name through and omits `--model` for
  `default`; `pi-gemini run --json` emits the `Outcome` contract.
- **Risks:** template drift from the parser (mitigated: the test imports the real function).
- **Deferred:** `run()` against a live app (a fake CLI on `GEMINI_APP_RUN_BIN` is used).

### Phase 2 — the extension

- **Deliverable:** the `gemini` tool, `/gemini` command, `package.json`.
- **Acceptance:** `pi -e ./pi-subagent/extensions` loads without warnings; `pi.getAllTools()`
  contains `gemini` with `exposure: "direct"`; `/gemini` is registered; a dry run against a
  fake CLI returns the outcome text; progress streams via `onUpdate`; abort kills the child
  group; the always-on delta is measured against a clean baseline and recorded.
- **Risks:** context cost above estimate; the description fails to make the tool
  discoverable. Mitigations: measure; the purpose clause; the skill.

### Phase 3 — skill, role, workflow integration

- **Deliverable:** `~/.pi/agent/skills/gemini/SKILL.md`, `<agentDir>/subagents/gemini.md`,
  a fan-out example.
- **Acceptance:** a workflow child with the role has the tool and the skill; the drift guard
  passes; the fan-out example runs (against a fake CLI) and reports pool queueing.
- **Risks:** the child not seeing the skill. Mitigation: the acceptance asserts the skill
  appears in a child's system prompt.

### Phase 4 — live E2E and measurement

- **Deliverable:** a live E2E gated behind `GEMINI_SUBAGENT_LIVE=1`; measured context cost;
  the README.
- **Acceptance:** with the flag and a live app, a small task returns a valid `result.md`;
  `.gemini-task/` is excluded; a 2-wide fan-out completes after `prepare-pool --count 2`.
- **Risks:** live flakiness (Accessibility, app state); pool slots accumulate. Mitigations:
  opt-in, a scratch project under `/tmp`, report the exit code.

---

## 13. Open questions and trade-offs

1. **Model names are not discoverable, and no tier selects a model (§6.1).**
   *Recommendation:* `default` or an explicit validated name; defer `list-models`.
   *Cost if wrong:* goal 4 is usable but not self-service until the subcommand exists.
2. **`direct` vs `deferred` exposure.** *Recommendation:* `direct`, measured in Phase 2.
   *Cost if wrong:* a few hundred always-on tokens; switching is one line.
3. **Long calls blocking vs background (§8.2).** *Recommendation:* block with progress by
   default (`background: false`) and opt into `background: true` for long tasks that should
   not hold the turn (outcome delivered via `pi.sendMessage` follow-up). *Cost / limit:* a
   running `background: true` task has no in-pi cancel tool (stop in Gemini.app or end the pi
   session), and callers must not edit/test/commit in the working tree during a background
   `edits: true` run.
4. **The parent-folder grant is wider than the project (§5.4).** *Recommendation:* the three
   layers, with the per-project link for sensitive repos. *Cost if wrong:* Gemini can read
   sibling projects. This is the most consequential risk in the design and it is
   **instruction-level, not sandbox-level**.
5. **Fan-out width vs pool slots (§8.1).** *Recommendation:* preflight `pool-free` and
   recommend `concurrency <= free slots`. *Cost if wrong:* queued agents wait or exit 13.
6. **`info/exclude` vs `.gitignore` (§5.1).** *Recommendation:* `info/exclude` by default,
   `--tracked` to opt in. *Cost if wrong:* a user who wants it shared must pass the flag.
7. **Structured output.** *Recommendation:* none needed — the tool returns text and the pi
   agent, which is the caller, can emit structured output itself when a workflow step asked
   for a schema. *Cost if wrong:* none identified; this is strictly simpler than the
   previous revision's fail-fast.
8. **The skill may not be loaded (10).** *Recommendation:* a purpose-bearing tool
   description, a trigger-shaped skill description, `/skill:gemini` documented.
   *Cost if wrong:* the agent uses the tool outside its competence — the exact failure the
   skill exists to prevent.

---

## 14. What changed from revision 1

| Revision 1 | Revision 2 |
|---|---|
| Gemini as a workflow **subagent** via a `PI_BIN` shim | Gemini as a pi **tool** |
| `gemini-shim`, pi RPC protocol, `execv` pass-through | **deleted** |
| Backend selection via a `geminidock/` model prefix | **deleted** |
| `promptGuidelines` carried the routing rule | the **skill** carries the discipline |
| Structured output unsupported, fail fast | **works naturally** — the pi agent structures it |
| Phase 0: record the RPC contract (UNVERIFIED) | **deleted** — the only unverified component |
| `strong` tier via a `[方案]` marker | **deleted** — it was a no-op |
| Shim signal/process-group handling | tool `signal` → kill the CLI group |

Three errors in the revision-1 grounding pack were found by the challenger and are
corrected here: `read-model` does not return `available_models`; the runner never sends an
`abort` command (cancellation is signal-driven); both `-e` and `--extension` spellings
matter. Only the third is still relevant, and only if a shim is ever revisited.
