# Design: Gemini as a pi subagent

Status: Round 4. Every factual claim about the existing system carries a `path:line`
citation. Claims I could not verify by reading code or running a command are marked
**UNVERIFIED** and are not relied on as facts. Sections 14-16 record what Rounds 2-4
changed.

Scope of this document: the design only. No implementation code is proposed here beyond
the interfaces and templates the design needs.

---

## 1. Goals, non-goals and the routing rule

### 1.1 Goal

Make the local Gemini desktop app (`/Applications/Gemini.app`) usable from pi as a
**subagent**: pi delegates suitable work to Gemini, Gemini does it, and pi decides what to
do with the outcome. There are four entry points:

1. **Workflow compatibility** -- inside a `workflow_bg` script, `agent(prompt, ...)` can run
   Gemini instead of a pi child, so one fan-out spawns N Gemini agents rather than N pi
   agents. The role file must not have to change to switch a call to Gemini.
2. **Slash command** -- `/gemini <task>` lets the user send a task proactively.
3. **Agent discoverability** -- a working pi agent knows the tool exists and when to use it.
4. **Model choice per task** -- the caller picks a Gemini model appropriate to the job.

The working model is delegation, not conversation: Gemini is a subagent that does the
dirty work and returns a finished outcome. It is not a peer the main agent chats with.

### 1.2 Non-goals

- Gemini does not edit the repository. It writes deliverables into its task directory and
  the main agent promotes what it keeps (section 5). "Review and report, never modify."
- No terminal, no network, no credentials for Gemini. Those stay on pi.
- No patch to `workflow-bg`; the `PI_BIN` seam is used as-is
  [`packages/workflow-bg/extensions/workflow-bg/runtime/rpc-agent.ts:175`].
- No new AX automation in this design. The core drives the existing
  `gemini-app-run` CLI, which is the tested interface to the app.
- No manual conversation creation. `gemini-app-run prepare-pool` already creates real
  task-mode conversations [`gemini-app-run:2286`], calling `prepare-pool-slot` per slot
  [`gemini-app-run:2299`].

### 1.3 Capability profile -- the normative routing rule

This is the single source of truth. The tool description, the prompt guidelines and any
skill must derive from it, not restate it.

**Route to Gemini** -- reading-intensive or generative, no terminal needed:

- Online research, source gathering, fact-finding
- Documents, reports, long-form writing, and editing a copy of a document
- Brainstorming, idea generation, naming, creative writing
- Error-log and stack-trace analysis
- Summarising long text, translation
- Code review and feedback -- read-only over the linked folder
- Cleaning and parsing unstructured data

**Keep on pi** -- Gemini is bad at these and often cannot do them:

- Writing or refactoring code, tests
- Anything needing a terminal: git, build, package installs
- Commands needing credentials (`gh`, `ssh`) or the network (`curl`)
- Multi-file edits and long-context code work

**Hard limits:** no terminal commands, no network commands; filesystem access is confined
to the folder Gemini has been granted (section 5); output arrives as files in a task directory;
Gemini.app Task mode has **no system prompt** (grounding pack section 2), so every instruction
must travel in the brief; the CLI's opening prompt only points at the brief
[`gemini-app-run:1226` `build_prompt`].

The boundary for "code review" and "parsing data" is **review and report, never modify**.

### 1.4 Glossary

Ambiguous terms are fixed here so the rest of the document and the implementation agree.

| Term | Meaning in this design |
|---|---|
| **task** | The work text the caller delegates, after the pi-workflow envelope is removed. It is *not* the task directory. |
| **task directory** | `<project>/.gemini-task/<task_id>/`, created by `create_task_dir` [`gemini-app-run:1209`]. The only place Gemini may write. |
| **project dir** | The absolute folder Gemini is granted and may read; the tool's `dir` argument, default `ctx.cwd`. |
| **pi model** | The `--model` value pi would use for a pi child, e.g. `anthropic/claude-opus-5`. |
| **Gemini model** | A model name the Gemini app exposes, e.g. `Neon`; opaque to this design. |
| **`geminidock/<v>`** | A reserved `--model` value that means "run this call on Gemini"; `<v>` is `default` or a Gemini model name. |
| **default** | Omit `--model`; the CLI uses `GEMINI_APP_DEFAULT_MODEL` or the current UI model [`gemini-app-run:2438`]. |
| **instructions** | System-level text for the call: the role body (via `--append-system-prompt`) plus the workflow phase lines. Travels in the brief, because the app has no system prompt. |
| **deliverable** | A file Gemini writes inside the task directory, normally `result.md`. Never a tracked project file. |
| **editing** | Producing an edited *copy* inside the task directory; it never means modifying the source file. "Review and report, never modify." |

---

## 2. Architecture

### 2.1 Components

```
 main pi agent
   |  (interactive)                          (workflow)
   |  gemini tool / /gemini command           agent(prompt, {model:"geminidock/..."})
   v                                                |
 pi-gemini-subagent extension (TS)                   v
   |                                         pi-gemini-shim (Python)   <-- PI_BIN seam
   |  spawns "pi-gemini run ... --json"              |  speaks pi RPC on stdin/stdout
   v                                                v
 +---------------------------------------------------------------+
 | gemini_core.py  (Python, importable module + "pi-gemini" CLI) |
 |  brief build | preflight | model select | run | result parse   |
 +---------------------------------------------------------------+
                              |  subprocess (blocking)
                              v
                    gemini-app-run  (unchanged CLI)
                              |
                              v
                    /Applications/Gemini.app  (Task mode)
```

### 2.2 Responsibilities and seams

**`gemini_core.py` -- the domain layer.** Builds the brief, runs preflight, selects the
model, invokes `gemini-app-run`, parses `result.md`, maps exit codes to outcomes, and sets
up isolation. It owns no pi protocol and no UI. It is the one place a rule lives
(coding-principles: one decision in one place).

**`pi-gemini-shim` -- protocol translation.** It implements the pi child RPC contract over
JSONL so the existing `workflow_bg` runner can drive it, and it owns the Gemini child
process lifecycle (spawn, timeout, signal teardown). It contains no brief or result logic.

**`pi-gemini-subagent` extension -- the pi surface.** Registers the `gemini` tool and the
`/gemini` command, maps their arguments to a `TaskSpec`, spawns the `pi-gemini` CLI, and
presents the outcome. It contains no Gemini knowledge beyond the routing rule text.

**`gemini-app-run` -- unchanged.** It is the tested CLI to the app. This design adds at most
one additive subcommand later (section 6.5), and nothing else.

### 2.3 Why the seams are where they are

- **Shim at the `PI_BIN` seam.** `workflow-bg` has no pluggable backend; the runner class
  is hardcoded [`engine.ts:334`], but the child binary is `options.piBinary ?? env.PI_BIN
  ?? "pi"` [`rpc-agent.ts:175`] and the env is copied from the parent
  [`engine.ts:226`]. A shim named by `PI_BIN` is therefore the only seam that needs no
  patch. Putting brief/result logic in the shim would make it untestable without the RPC
  protocol, so that logic lives in the core instead.
- **Core at the CLI seam.** `gemini-app-run` already owns task-dir creation, the brief
  copy, the quality gate and the exit codes. Re-implementing any of that in the core would
  duplicate behaviour the repo tests. The core orchestrates, it does not automate the app.
- **Extension at the process seam.** pi extensions are TypeScript (loaded by pi's jiti
  loader); the core is Python. The process boundary (`pi-gemini run --json`) keeps both
  sides in their own language and lets the extension stay a thin adapter.
- **Task directory at the isolation seam.** `create_task_dir` already writes everything
  under `<project>/.gemini-task/<task_id>/` [`gemini-app-run:1209`]. Isolation is a
  property of that boundary, not of any component's code.

### 2.4 Backend selection (the one design decision the workflow entry point needs)

The shim decides per invocation:

- `--model geminidock/<v>` present -> run Gemini; `<v>` is `default` or a Gemini model
  name (section 6).
- otherwise -> `os.execv` the real pi with the same argv, so every non-Gemini workflow
  child behaves exactly as before.

Why the model channel:

- It is per call: `agent(prompt, { model: "geminidock/default" })` switches one call, not
  the whole run. A single global `PI_BIN` can therefore serve a mixed fan-out.
- It carries the model choice too (goal 4), so one channel answers two requirements.
- It does not touch the role file. `withRolesPreamble` applies a role's `model` front
  matter only when the call omits `model` [`roles.ts:160` `withRolesPreamble`,
  `:176`]; an existing
  role used with `{ model: "geminidock/..." }` is unchanged. A role *may* set
  `model: geminidock/default` to default to Gemini, but no existing role must.
- `model` is validated only as an optional string
  [`runtime/workflow.ts:381`], so a reserved prefix passes through untouched.

`geminidock/` is used rather than `gemini/` to avoid colliding with any real pi provider
named `gemini`. The prefix is stripped by the shim and never reaches pi.

---

## 3. Interfaces

### 3.1 Core module (`pi-subagent/gemini_core.py`)

```python
@dataclass(frozen=True)
class TaskSpec:
    task: str                       # the delegated task, required
    project_dir: Path               # absolute; the folder Gemini may read
    instructions: str = ""          # role body + workflow child lines
    model: str = "default"          # "default" | explicit Gemini model name
    timeout_min: float = 15.0
    acceptance: tuple[str, ...] = ()
    quality_gate: bool = True

@dataclass(frozen=True)
class Outcome:
    status: str          # "ok" | "partial" | "blocked" | "failed" | "aborted"
    exit_code: int
    task_dir: Path | None
    result_path: Path | None
    result_text: str     # result.md content, or "" when absent
    conv_id: str | None
    model: str | None
    error: str | None
    retryable: bool
    user_action: str | None

def build_brief(spec: TaskSpec) -> str
def ensure_excluded(project_dir: Path) -> bool
def resolve_mount(project_dir: Path) -> dict          # wraps `resolve-mount --json`
def pool_free(project_dir: Path) -> dict              # wraps `pool-free --json`
def select_model(model: str) -> str                   # returns "" (default) | name
def run(spec: TaskSpec) -> Outcome
def parse_result(result_path: Path) -> tuple[str, str]    # (status, text)
def classify_exit(code: int, stderr: str, task_dir: Path | None, signalled: bool = False) -> Outcome
```

**Failure modes.**

- `build_brief`: raises `ValueError` on an empty task or a non-absolute `project_dir`.
  Pure; no I/O.
- `ensure_excluded`: returns `False` when `project_dir` is not inside a git repository;
  never raises (best effort). Uses `git -C <dir> rev-parse --git-path info/exclude`, which
  for a linked worktree resolves to the repository's shared exclude file (verified: this
  worktree returns `/Users/example/Projects/OSS/geminidock/.git/info/exclude`).
- `resolve_mount` / `pool_free`: return the raw dict; on CLI failure they return
  `{"ok": False, "error": ...}` rather than raising, so preflight can degrade.
- `select_model`: pure mapping; never fails. `"default"` -> `""`; any other value is
  returned unchanged as the explicit name. No tier is inferred (section 6).
- `run`: the only function that performs the dispatch. Returns an `Outcome`; it never
  raises for a Gemini-side failure. It raises only for a programming error (missing CLI).
- `parse_result`: missing/unreadable file -> `("failed", "")`.
- `classify_exit`: total over the documented exit codes; unknown codes -> `failed`,
  `retryable=False`, error naming the code.

### 3.2 Extension tool schema

```
gemini(
  task:        string   (required)  the task to delegate
  dir:         string   (optional)  project folder; default ctx.cwd
  model:       string   (optional)  "default" | an explicit Gemini model name
  timeout_min: number   (optional)  default 15
)
```

- The `promptGuidelines` are generated from `routing-rule.md` (section 9), so the routing
  rule is stated once; the description is a short summary, not the whole rule (section 9).
- Exposure: `direct`, so the model sees it and the guidelines apply (goal 3). The schema is
  deliberately four scalar fields to keep the always-on cost low (section 9).
- The tool returns the `Outcome` as text: a header (status, task dir, result path, model),
  then `result.md`, then the user action on failure. `isError: true` on `failed`/`aborted`.

`/gemini <task>` registers `handler(args, ctx)`. `args` is the raw text after the command;
`ctx.cwd` is the project dir. It calls the same core through `pi-gemini run --json` and
notifies via `ctx.ui.notify`.

### 3.3 Shim argument and RPC contract

**Arguments parsed** (all other pi arguments are ignored for the Gemini path):

| Argument | Use |
|---|---|
| `--model <v>` | required to enter the Gemini path when `v` starts with `geminidock/`; the remainder is `default` or a Gemini model name |
| `--append-system-prompt <v>` | resolve each occurrence like pi does: if `v` is an existing file path, read its contents; otherwise use `v` as literal text. Append the resolved texts in argument order (role body first, then the workflow child lines), joined with `\n\n` like pi [`dist/core/agent-session.js:1434`]. Can repeat |
| `--thinking <level>` | ignored: the Gemini app exposes no thinking-level control through this CLI (section 6) |
| `--session`, `--no-session`, `-e`, `--extension`, `--skill`, `--tools`, `--exclude-tools` | ignored on the Gemini path, except the structured-output check below. Note both extension spellings: pi aliases `-e` and `--extension` [`dist/cli/args.js:193`], and the runner uses `-e` for the child extension list but `--extension` for the structured-output extension |

The file-or-literal rule is pi's own: `resolvePromptInput` reads the file when the path
exists and otherwise returns the string unchanged
[`dist/core/resource-loader.js:114-127`], and the flag help says "Append text or file
contents" [`dist/cli/args.js:340`]. Both forms occur in one call: `runner.ts:195-197`
passes the role file path, then `runner.ts:218` passes the literal
`childPromptLines()` strings [`child-access.mjs:21`, `:28`]. A shim that always read the
value as a path would try to open a sentence. This is a blocker-class detail, so the
shim's handling of it is a Phase 2 acceptance condition.

**Structured output is unsupported.** When the caller passes `schema`, the runner writes a
per-run `structured_output` extension and expects the child to call it, then reads the JSON
it wrote [`rpc-agent.ts:240-245`, `:258-259`, read at `:210`]. The runner passes it as
`--extension <path>` [`rpc-agent.ts:245`], while the child extension list uses `-e`
[`runner.ts:189-190`]; pi accepts both spellings [`dist/cli/args.js:193`]. The shim ignores
extensions and returns text, so the run would fail with the runner's generic `Subagent
finished without calling structured_output`. The shim must therefore scan **both** `-e` and
`--extension` values for a basename starting with `structured-output-extension` and fail
the turn immediately with a clear message (`schema is not supported on the Gemini path;
use a pi agent for structured output`). Supporting it (writing the validated JSON to the
extension's output path) is deferred; it is listed in section 13.

**Pass-through:** if `--model` is absent or does not start with `geminidock/`,
`os.execv(PI_REAL_PI or "pi", argv)` replaces the shim. The real binary must be resolved
from PATH (the shim has a distinct name, so this is not recursive) or from `PI_REAL_PI`.

**RPC:** JSONL on stdin/stdout, one JSON object per line, `\n`-terminated
[`docs/rpc.md`]. The shim answers exactly the commands the runner issues and emits the
events it consumes [`runtime/rpc-agent.ts`]:

| Direction | Record | Shim behaviour |
|---|---|---|
| in | `{id,type:"prompt",message:"Task: ..."}` | split the envelope (below), start the Gemini run, reply `{id,type:"response",command:"prompt",success:true,data:{disposition:"started"}}` |
| in | `{id,type:"get_last_assistant_text"}` | reply `{id,type:"response",command:"get_last_assistant_text",success:true,data:{text:<outcome text>}}` |
| in | `{id,type:"get_session_stats"}` | reply `{id,type:"response",command:"get_session_stats",success:false}`. Both `id` and `command` are required: the runner tolerates the failure only when `msg.command === "get_session_stats"`, and it also requires the response to correlate by id [`rpc-agent.ts:467`, `correlates` at `:417-420`]. A reply missing either is treated as a fatal rejection |
| out | `turn_start` | one per Gemini run |
| out | `message_end` | `{message:{role:"assistant",content:[...],stopReason:"stop"}}`; `stopReason:"error"` with `errorMessage` on failure |
| out | `turn_end` | after `message_end`; triggers the runner's `get_session_stats` |
| out | `agent_end` | `{messages:[...],willRetry:false}` |
| out | `agent_settled` | `{aborted:false}` (or `true` after abort) -- the completion marker |

The runner treats `agent_settled` as completion, reads `message_end.message.stopReason` to
detect a failed turn, and then asks for the text [`rpc-agent.ts:471,498,518`]. No
`message_update` stream is required for correctness; the shim may emit it for progress.

**There is no `abort` command on this path.** Cancellation is signal-driven: the runner
registers `options.signal` and calls `done()` plus process-group SIGTERM/SIGKILL
[`rpc-agent.ts:442-444`, teardown at `:375`]; it never writes an `abort` record. The
shim must handle SIGTERM/SIGINT itself, not an inbound JSON command. (The grounding pack's
"four commands" list is wrong on this point.)

**Prompt envelope.** The runner sends `Task: ` + `buildPrompt()`, where `buildPrompt`
joins, with blank lines, `this.instructions`, `options.instructions`, the line
`Task label: <label>`, and the task [`rpc-agent.ts:295-308`]; the workflow runtime always
sets a label and may prepend phase lines [`runtime/workflow.ts:173`, `:404-409`].
`this.instructions` is unset because `engine.ts:334` constructs the runner without it, and
`options.instructions` is unset unless a phase/agentType/isolation applies
[`runtime/workflow.ts:404-409`, `state.currentPhase` starts undefined at `:110`]. So the
**common** message has no blank line before the label:

```
Task: Task label: agent 1

Summarise the README.
```

while a phased call is `Task: Workflow phase: research\n\nTask label: agent 1\n\n<task>`.
A rule keyed on `\n\nTask label: ` therefore misses the common case and would leak
`Task label: agent 1` into the delegated task. The correct rule is: strip the leading
`Task: `; find the **first line that starts with `Task label: `** (at the start of the
string or after a blank line); treat everything before that line as the brief's
instructions; drop the label line and the blank line after it; and use the remainder as the
task. If no such line exists, the whole remainder is the task (defensive). The label is a
single line by construction (`optionalString(...).trim()`
[`runtime/workflow.ts:162`]), so the first matching line is unambiguous; a caller-injected
newline in the label is out of contract. This is a Phase 2 acceptance condition, and the
no-phase message above is its primary fixture.

**Signal contract.** The parent spawns the child detached and, on timeout or abort, signals
its whole process group with SIGTERM then SIGKILL [`rpc-agent.ts:322`, teardown at `:375`].
The shim must therefore spawn `gemini-app-run` in the shim's own process group (the
default; do not use `start_new_session=True`, which would escape the group kill) and
install SIGTERM/SIGINT handlers that forward termination to that child, so a cancelled
workflow does not leave a dispatch running. `gemini-app-run` maps a signal to exit 130
once a conversation is leased [`gemini-app-run:2529`], but to exit 13 when the signal
arrives before dispatch starts [`gemini-app-run:2512-2524`]. The shim must not infer
`aborted` from the child code alone: if the shim itself was signalled, it reports
`aborted` regardless of the child's exit code (section 7).

---

## 4. Brief template and the parser contract

### 4.1 The parser contract the template must satisfy

`check_result_quality` [`gemini-app-run:1378`] machine-checks `result.md`:

- first non-empty line matches
  `^(?:[#>*\-\s]*)(?:状态|Status)\s*[:：]\s*(ok|partial|blocked|完成|部分完成|停下|关卡|没做成)\b`
  with `re.IGNORECASE` [`gemini-app-run:1389`];
- each of `QUALITY_REQUIRED_SECTIONS` = 结果/Result, 改动/Changes, 验证/Verification,
  没做完/Unfinished, 要我接手/Handover must appear as a heading or bold label
  [`gemini-app-run:247`, `:1391`];
- the brief's acceptance heading is read as
  `^##\s*(?:怎么算过|验收标准|验收|Acceptance criteria|Acceptance|How it is judged)\s*$`
  [`gemini-app-run:1405`];
- **every backticked filename in that acceptance section must exist under `project_dir`**,
  except `brief.md` and `result.md` [`gemini-app-run:1409-1418`];
- **if the acceptance text matches `测试|单测|pytest|test|通过|pass|passes|passed`
  (case-insensitive), the Verification body must contain a digit**
  [`gemini-app-run:1419-1423`];
- the Verification body is delimited by `没做完|要我接手|Unfinished|Handover`
  [`gemini-app-run:1420`];
- the last non-empty line of `result.md` must be `DONE`
  [`check_result_done`, `gemini-app-run:1303`].

The English alternatives are accepted, so the template is English-only. The gate is enabled
either by `--quality-gate` or automatically when the brief contains the literal
`Status: ok|partial|blocked` [`gemini-app-run:1375`]. The design passes `--quality-gate`
explicitly for determinism. The last two checks are the easy ones to trip by wording: an
acceptance bullet that names a file makes that file mandatory, and an acceptance bullet
containing the word "test" makes a number mandatory in Verification.

### 4.2 The template (single source: `pi-subagent/brief_template.md`)

Placeholders are `<...>`. `build_brief` fills `<acceptance>` from `TaskSpec.acceptance`;
when it is empty it uses the safe default lines shown, which name no file and no test
keyword. The first line is not a model marker: `[方案]` does not select a model (section 6),
so the template does not emit it.

```
# Gemini task brief

## Task
<task>

## Working rules
- Work only inside the project folder <project_dir>.
- Do not modify, create or delete any file outside this task directory.
- This is a read-and-report task: do not modify any existing project file.
- You have no terminal and no network. Use only the files you can read.

## Role and constraints
<instructions>

## How it is judged
<acceptance>

## Output contract
Write your result to result.md in this task directory (the folder holding this
brief.md). result.md MUST have this shape:

Status: ok|partial|blocked
## Result
## Changes
## Verification
## Unfinished
## Handover

The last non-empty line of result.md MUST be exactly DONE.
```

The default `<acceptance>` text is:

```
- The result file below exists and follows the output contract exactly.
- Every factual claim cites a path that exists in the project.
- The Verification section reports the exact check and a concrete number.
```

### 4.3 The test that pins it

`test_brief_template_passes_quality_gate` (unit, no app): load `gemini_core`, build a brief
from a sample `TaskSpec`, then render a synthetic `result.md` that follows the template and
run it through `check_result_quality` (imported from the CLI module by path, the pattern
used by `test_quality_gate_accepts_english_and_chinese_results` at
`test_gemini_app_run.py:4635`, which calls `check_result_quality` at `:4660`). Assert
`(True, [])` for both the default acceptance and an acceptance that names a real file.

**What it can fail on:** a changed first-line status keyword, a renamed or dropped section
label, a changed acceptance heading, a missing final `DONE`, an inserted filename inside
the acceptance section that does not exist, a test keyword in the acceptance without a
digit in Verification, and a `TaskSpec.acceptance` value that `build_brief` fails to
interpolate (it would leave the literal `<acceptance>`). Each makes
`check_result_quality` return issues or the interpolation assertion fail. To prove the
test can fail, the plan is to break the template once (drop `Handover`) and see it fail
before committing the test.

---

## 5. Isolation design

**Rule: Gemini writes, the main agent commits.** Gemini-generated content is never
committed directly.

1. **Un-committable without touching tracked files.** Before dispatch,
   `ensure_excluded(project_dir)` appends `.gemini-task/` to the repository's
   `info/exclude`, resolved with `git -C <dir> rev-parse --git-path info/exclude`. This
   file is per-clone and untracked, so the harness never modifies a tracked file
   (GeminiDock's own `.gitignore` already lists `.gemini-task/`, verified). For a linked
   worktree the path resolves to the shared repository exclude; that is the intended
   behaviour. Not a git repo -> skip, and record that in the outcome.
2. **Brief contract.** The template's Working rules and Output contract confine all writes
   to the task directory. The CLI's own opening prompt repeats the location and the
   identity markers [`gemini-app-run:1226`].
3. **Deliberate promotion.** The outcome returns `result.md` plus the task dir; the main
   agent reads, edits and commits. Nothing in this design copies files into the repo.

**Security caveat (must be surfaced to the user).** The app's grant is a *parent* folder
bookmark, and `resolve-mount` may report a parent mount
[`gemini-app-run:2122` `cmd_resolve_mount`]. Gemini can therefore read sibling projects
under that parent, not only the target project. The design cannot narrow this from outside
the app; the brief tells Gemini to stay in the project, but the app-level grant is wider.
This is an accepted risk, stated in the tool description and in the README.

---

## 6. Model selection

### 6.1 What is actually true

- `gemini-app-run --model <name>` passes an explicit name to the helper's `dispatch`
  [`gemini-app-run:2771`]; the effective model is computed at [`gemini-app-run:2438`], and
  the task state records `requested_model_tier` at `:2468` and the probed `model_tier` at
  `:2470`. An explicit name test exists
  (`test_explicit_model_flag_passed_to_dispatch_and_recorded_in_state`,
  `test_gemini_app_run.py:3685`).
- With no `--model`, `GEMINI_APP_DEFAULT_MODEL` is used, else the current UI model
  [`docs/reference.md` section 4; `gemini-app-run:2438`].
- A brief whose first line contains `[重]` or `[方案]` is only *recorded* as requesting the
  strongest tier. The CLI probes the current tier with `read-model` and warns when it is
  AX-unreadable [`gemini-app-run:1321`, `:2439-2442`], but it does not switch the model: the
  helper receives `--model` only when `effective_model` is non-empty
  [`gemini-app-run:2770-2771`], and `selectModelIfNeeded` switches only when `targetModel`
  is non-empty [`ax_helper.swift:3557-3558`]. The marker is advisory telemetry, not a
  selection. **This is a correction to the Round 1 draft, which wrongly treated `[方案]`
  as selecting the strongest tier.**
- The helper validates a requested name by cycling the "Next Model" menu and restores the
  original on failure [`ax_helper.swift:1978` `selectModelIfNeeded`]. On failure it returns
  the switchable names in `available_models` [`ax_helper.swift:2014`], and it exits the
  helper with `code:14` [`ax_helper.swift:3558-3566`].

### 6.2 Correction to the grounding pack

The grounding pack (section 4.2) states that `read-model --json` returns `available_models`. This
is **not** what the code does: `read-model` emits `model_tier` and `model_readable` only
[`ax_helper.swift:4793-4815`], and the CLI wrapper prints just `model_readable`,
`model_tier`, `message` [`gemini-app-run:1349` `probe_model_tier`, `:3546`]. The
`available_models` field exists on `JSONResult` [`ax_helper.swift:110`] but is populated
only by a dispatch/continue that attempts a model switch
[`ax_helper.swift:3576`, `:4147`]. Therefore model names are **not** discoverable by
`read-model` today. The design below does not depend on the false claim.

### 6.3 The design

`model` is one of exactly two things:

- `default` -- omit `--model`; honour `GEMINI_APP_DEFAULT_MODEL` or the current UI model.
- `<Name>` -- pass `--model <Name>`; the CLI validates and switches, or fails.

There is no tier value. A `strong` tier would be a no-op (section 6.1), so exposing it
would be a lie in the API. Choosing "the strongest" therefore means naming the model the
caller wants, and section 6.5 says how to learn the names. `effort` / `--thinking` is
ignored on the Gemini path: the app exposes no thinking-level control through this CLI.

**Validation and fallback.**

- The adapter does **not** probe the tier and does not carry a `model_readable` field. The
  CLI runs `probe_model_tier()` only when the brief carries a `[重]`/`[方案]` marker or
  `GEMINI_APP_PROBE_MODEL=1` [`gemini-app-run:2440`]; the adapter emits no marker, so that
  path is never taken and the warning at [`gemini-app-run:2441`] is unreachable here. The
  Round 2 draft cited it as if the adapter read it; it does not. The current model is
  whatever the app has, which is exactly the meaning of `default`.
- An explicit name is validated by the CLI at dispatch. On failure the helper exits 14 with
  the switchable list in the error text [`ax_helper.swift:3558-3566`]; `classify_exit`
  surfaces that list as `user_action` and marks the outcome `retryable=False` (retrying the
  same bad name cannot help). Section 7 carries this as its own 14 branch, because a bare
  "send prompt failed" would hide the list.

### 6.4 Why not hardcode names

Only `Neon` and `Hydrogen` appear in the docs as examples [`docs/reference.md` section 3]. The
switchable set is account- and app-version-dependent, so the design treats names as opaque
strings discovered or validated at runtime.

### 6.5 Deferred: a real model list

Because `strong` is gone, the only way to name a non-default model is to know its name, and
`read-model` returns only the current one. The additive change that closes this is to extend
`read-model --json` (or add `list-models`) to cycle the "Next Model" menu, collect the names
[`ax_helper.swift:1993-2010`], and restore the original. That is a new CLI feature with a UI
side effect and it needs Accessibility, so it is deferred and listed as an open question
(section 13). Until it exists, the caller uses the names the app shows (for example `Neon`,
`Hydrogen` [`docs/reference.md` section 3]) or the switchable list from a failed switch. This is
an accepted limitation of goal 4: model *choice* works, model *enumeration* is manual.

---

## 7. Error handling

Every documented exit code [`gemini-app-run:257` block; `docs/reference.md` section 2] maps to one
adapter behaviour. `retryable` means "the adapter may retry the same dispatch once"; it
never means an unbounded loop.

| Code | Meaning | Adapter behaviour | retryable |
|---|---|---|---|
| 0 | success, result.md ends in `DONE` | read result.md; status from its first line (`ok`/`partial`/`blocked`) | n/a |
| 2 | bad arguments / missing dir or brief | fail; this is an adapter bug -- report the message verbatim | no |
| 10 | no Accessibility permission | fail; user action: grant Accessibility to the host app and `gemini-ax-helper` | no |
| 11 | Gemini.app unavailable | fail; user action: install/open the app, then retry | once |
| 12 | session/task-mode error | retry once (transient app state), then fail | once |
| 13 | overloaded; see the sub-classification below | classify from the error text and preflight, then act as the sub-table says | conditional |
| 14 | send prompt failed **or** model switch failed | if the error text names a model/switchable list, surface it as `user_action` and do not retry; otherwise the CLI already redispatches in a new chat up to its internal limit [`gemini-app-run:2845`], and on the final 14 it fails | no |
| 15 | helper compile/run failure | fail; user action: `xcode-select --install`, rerun `install.sh` | no |
| 16 | conversation stopped without `DONE` | read the partial result.md; return `partial`; offer `--conv-id` follow-up | no |
| 17 | needs-attention (human confirmation) | fail; user action: check the conversation; `dismiss-backup-prompt` may clear a backup card | no |
| 18 | unhealthy follow-up target | fail; suggest a fresh dispatch | no |
| 19 | conversation lost | fail; suggest a fresh dispatch | no |
| 124 | overall timeout | read the partial result.md; return `partial`; user may raise `timeout_min` or follow up | no |
| 130 | interrupted after a conversation was leased | return `aborted` | n/a |
| other | unknown | fail; error names the code and the last stderr line | no |

**Exit 13 is overloaded and must be sub-classified.** The code is emitted for at least six
distinct causes: folder not linked [`gemini-app-run:2500`]; SIGTERM before dispatch starts
[`:2512-2524`]; `dispatch.lock` wait timeout [`:2556`, `:2670`, `:2743`]; dispatch-phase
8-minute timeout [`:2577`, `:2661`, `:2736`]; Gemini.app manually closed [`:2657`, `:2882`];
and `pool_all_busy` [`:2853-2864`]. A single row cannot classify them. `classify_exit` must:

1. If the shim itself received SIGTERM/SIGINT, return `aborted` regardless of the child
   code. The shim owns this decision and passes it as `signalled=True` to `classify_exit`
   (the signature in section 3.1); `classify_exit` itself never inspects signals. This is
   the only reliable signal for a runner cancel (section 3.3).
2. Else, prefer the structured `pool_all_busy` flag / error text when present -> "run
   prepare-pool", retryable once slots exist.
3. Else, run the cheap preflight (`resolve-mount --json`): unconnected -> "add the parent
   folder", not retryable.
4. Else, treat the error text as a dispatch/lock timeout or app-closed -> fail with the
   message and `retryable=True` for app-closed, `retryable=False` for a phase timeout (the
   8-minute bound will repeat).

**Exit 14 also covers a model switch failure.** The helper emits `code:14` when
`selectModelIfNeeded` fails [`ax_helper.swift:3558-3566`]; `cmd_run` then assigns
`state["exit_code"] = code if code != 0 else 14` and returns it
[`gemini-app-run:2898`, `:2906`]. `classify_exit` must detect that
text and surface the list; otherwise the user sees "send prompt failed" and never learns
which names work.

For the shim, a `failed` outcome is emitted as `message_end` with
`stopReason:"error"` and `errorMessage`, so the runner fails the agent. A `partial` outcome
is a **successful** agent turn whose text says `partial`; the caller decides. An `aborted`
outcome is emitted as `message_end` with `stopReason:"aborted"` and
`agent_settled{aborted:true}`.

---

## 8. Concurrency

**A fan-out is a queued fan-out.** Dispatch is serialized:

- `dispatch.lock` is a two-level priority + FCFS queue lock, mutually exclusive on
  dispatch.lock [`gemini-app-run:1043`].
- The overall dispatch phase has an 8-minute bound; no `conv_id` by then releases the lock
  and exits 13 [`gemini-app-run:192`, `:1147`].
- `pool_all_busy` retries with backoff and then exits 13 with advice to run `prepare-pool`
  [`gemini-app-run:95`, `:2863`].

What one `agent(prompt, {model:"geminidock/default"})` call does:

1. The runner spawns the shim; the shim spawns `gemini-app-run` and blocks.
2. `gemini-app-run` queues on `dispatch.lock`, leases an idle pooled conversation or
   creates one, sends the opening prompt, then polls `result.md` until `DONE`.
3. On success it prints the result path; the shim reads `result.md` and emits the RPC
   completion sequence; the runner returns the text to the workflow.

**What must be provisioned.** N concurrent Gemini agents need N reusable conversations in
the pool, one per mount, created ahead of time with
`gemini-app-run prepare-pool --dir <parent> --count N` [`gemini-app-run:2286`]. Without a
pool the CLI can auto-discover idle historical conversations, and `--allow-folder-menu`
can create a slot on demand, but that may pop a window and is opt-in
[`docs/reference.md` section 5]. The design recommends:

- The interactive tool and `/gemini` run a cheap preflight: `resolve-mount --json` then
  `pool-free --json` [`gemini-app-run:2122`, `:2207`]. Unconnected -> fail with the exact
  `prepare-pool` command. Fewer free slots than requested -> warn.
- The workflow fan-out width is the caller's `concurrency` option in `workflow_bg`. The
  design recommends `concurrency <= free slots`, and the README says so.

**Cancellation.** A cancelled workflow signals the shim's process group (section 3.3). The
conversation may keep generating in the app, but its pool lease is tied to a live PID and
is reaped on exit, and the CLI's health checks skip a still-running conversation, so it is
not reused until it stops.

---

## 9. Context budget

Always-on cost of each artifact, with reasoning. The measured reference points: a clean
session is 2 727 tokens; a single `direct` MCP tool (`gemini-app`, 848 tokens) raised it by
1 795 with skills and other tools present; `codemode` exposure kept the schema out of
context entirely (context pack section 3.5).

| Artifact | Exposure | Estimated always-on cost | Basis |
|---|---|---|---|
| `gemini` tool | `direct` | ~180-300 tokens | 4 scalar params; a **short** description (one or two sentences); the full routing rule is not in the description |
| `promptGuidelines` | in the rules section | ~150-250 tokens | 4-6 bullets naming the tool, derived from section 1.3 |
| `/gemini` command | command list | ~10-20 tokens | name + one-line description |
| Routing rule file | not in context | 0 | read by the extension at load, not sent to the model |
| Shim, core, role file | not in context | 0 | child processes / not loaded |

**Total estimate: ~350-600 tokens**, and it must be measured in Phase 3 (UNVERIFIED until
then). The split matters: the tool description stays short (what the tool is), and the
route/keep rule lives in `promptGuidelines` (when to use it), because guidelines are only
present while the tool is active. Deriving the description from the *whole* `routing-rule.md`
would inflate it toward the measured 848-token `gemini-app` MCP schema, so the design does
not do that. The design also keeps it low by using one `direct` tool with scalars, not a
namespace of tools, and by not shipping a skill that restates the routing rule. If the
measurement is too high, the fallback is `deferred` exposure plus `tool_search` (the model
still discovers it, but the schema leaves the prompt); that trades discoverability for
context and is the main trade-off in section 13.

---

## 10. File layout

All new artifacts live in the repository under `pi-subagent/`, and are installed outside
the pi installation so they survive package updates (constraint section 6). `gemini-app-run`
itself is unchanged except for the deferred section 6.5 subcommand.

```
pi-subagent/
  package.json                 pi package manifest: name, pi.extensions -> ["./extensions/index.ts"]
  extensions/
    index.ts                   extension entry: registers the tool and /gemini
    routing.ts                 loads routing-rule.md and builds description/guidelines
    pi-gemini.ts               spawns `pi-gemini run --json` and maps the Outcome
  routing-rule.md              the section 1.3 text, the single source for prompt wording
  gemini_core.py               the core module (section 3.1)
  pi-gemini                    CLI wrapper over gemini_core (used by the extension)
  gemini-shim                  executable Python shim (section 3.3); installed as pi-gemini-shim
  brief_template.md            the section 4.2 template
  README.md                    install, usage, the security caveat, pool provisioning
  tests/
    test_brief_template.py
    test_gemini_core.py
    test_gemini_core_run.py
    test_shim_rpc.py
    test_extension_manifest.py
    test_e2e_gemini_tool.py     # opt-in: GEMINI_SUBAGENT_LIVE=1
```

Install paths (out-of-tree):

- `~/.local/share/geminidock/pi-subagent/` -- a copy of the directory, mirroring the
  `install.sh` pattern (`INSTALL_DIR` default `~/.local/share/geminidock`,
  `install.sh:8`).
- `~/.local/bin/pi-gemini-shim` -> symlink into the installed copy (same pattern as the
  existing `gemini-app-run` symlink, `install.sh:248`).
- The pi package: `pi install ./pi-subagent` (a local path is loaded from its resolved
  location without copying; `docs/packages.md`, "Choose a source"). This writes to
  `~/.pi/agent/settings.json`, never into the pi installation.

No file outside `pi-subagent/` in the repository is modified, except the additive CLI
change deferred in section 6.5.

---

## 11. Per-phase implementation plan

Each phase states its deliverable, its acceptance check, its risks and what it defers.

### Phase 0 -- de-risk the RPC contract (the one UNVERIFIED item)

The grounding pack's section 3.2 marks the exact event shapes and ordering the parent tolerates as
UNVERIFIED ("reading is not running"). This is the first thing to settle.

- **Deliverable:** a recorded fixture of a real child's RPC stream and a test that pins it.
  A harness spawns `pi --mode rpc --no-session` as `driveChild` does (prompt
  `Task: ...`, `--exclude-tools` per `rpc-agent.ts:239`), records stdout JSONL, and asserts the sequence: `response` to `prompt`,
  then `turn_start`/`message_end`/`turn_end`/`agent_end`/`agent_settled`, then the
  `get_last_assistant_text` response. A second recording captures a provider error
  (`stopReason:"error"`); the abort case is exercised by aborting the run, not by sending
  a command, because no `abort` record exists (section 3.3).
- **Acceptance check:** the fixture reproduces on the machine; a stub shim that replays the
  fixture is accepted by the runner's logic in a test (drive `RpcWorkflowAgent` with
  `PI_BIN` pointing at the stub and assert the returned text and failure propagation).
  **The stub must echo the incoming request id on every `response`**: the runner accepts a
  `get_last_assistant_text` response only when its id is in the set of ids it issued
  [`rpc-agent.ts:457-462`, `correlates` at `:417-420`]. A naive replay of the recorded
  `wf:N` ids fails, because the driving parent mints its own `wf:N`. Id-echoing is an
  explicit Phase 0 acceptance condition, not an implementation detail.
- **Risks:** the runner may require a field we did not record (for example `data.contextUsage`
  in `get_session_stats`, or a `message` shape on `message_end`); ordering may matter more
  than the code suggests. Mitigation: record, do not assume. The abort case is triggered by
  calling `AbortController.abort()` on the run, not by recording an inbound command: the
  runner never writes an `abort` record (section 3.3), it calls `done()` and tears the
  process group down [`rpc-agent.ts:442-444`]. The test asserts the run rejects and no
  Gemini child survives.
- **Deferred:** nothing. Phase 0 produces no user-facing artifact.

### Phase 1 -- core module and brief

- **Deliverable:** `gemini_core.py` with `build_brief`, `ensure_excluded`, `parse_result`,
  `classify_exit`, `select_model`; `brief_template.md`; `pi-gemini` CLI.
- **Acceptance check:** the brief passes `check_result_quality` against a synthetic
  `result.md` (section 4.3), including a `TaskSpec.acceptance` that names a real file;
  `classify_exit` returns the section 7 row for every documented code, including the exit-13
  sub-classification and the exit-14 model branch; `ensure_excluded` is idempotent and skips
  non-repos; `select_model` maps `default` -> `""` and passes an explicit name through.
- **Risks:** the template drifts from the parser. Mitigation: the pinning test imports the
  real `check_result_quality`, not a copy.
- **Deferred:** `run()` (needs a dispatch path) may be stubbed behind a fake CLI.

### Phase 2 -- shim

- **Deliverable:** `gemini-shim` with the Gemini path and the pass-through path; tests with
  a fake `gemini-app-run` on `GEMINI_APP_RUN_BIN` / PATH.
- **Acceptance check:** the fake CLI prints a result path; the shim emits the Phase 0
  sequence and returns the result text; a `--model` without the prefix execs the real pi
  (asserted by a fake `PI_REAL_PI`); SIGTERM during a run kills the fake CLI. Three
  envelope cases are explicit acceptance conditions: (a) repeated `--append-system-prompt`
  with one existing file path and one literal sentence produces both texts, in order; (b)
  both exact message shapes yield `<task>` as the task: the no-phase
  `Task: Task label: agent 1\n\n<task>` (the common case, with no leading blank line) and
  the phased `Task: Workflow phase: research\n\nTask label: agent 1\n\n<task>`; (c) a
  `--extension` value whose basename starts with
  `structured-output-extension` (and the `-e` spelling) fails with the clear unsupported
  message, not the runner's generic error.
- **Risks:** the pass-through must be byte-faithful; signal handling must not leak a
  dispatch. Mitigation: `execv` for pass-through, a group kill plus handler for Gemini.
- **Deferred:** session-key mapping to a Gemini conversation.

### Phase 3 -- extension

- **Deliverable:** the `gemini` tool, `/gemini` command, `routing-rule.md`,
  `package.json`; measured context cost.
- **Acceptance check:** `pi -e ./pi-subagent` loads without warnings; `pi.getAllTools()`
  contains `gemini` with `exposure:"direct"`; the command is registered; a dry run with a
  fake CLI returns the outcome text; the always-on delta is measured against a clean
  baseline and recorded in the README.
- **Risks:** context cost above the estimate; the guidelines are ignored because they do
  not name the tool. Mitigation: measure; every bullet names `gemini`.
- **Deferred:** a skill; `deferred`/`codemode` exposure switch if measurement demands it.

### Phase 4 -- isolation, live E2E, fan-out

- **Deliverable:** `ensure_excluded` wired into `run`; a live E2E gated behind an explicit
  flag; a fan-out example.
- **Acceptance check:** with the flag set and a live app, a small task returns a valid
  `result.md`, `.gemini-task/` is excluded, and a 2-wide fan-out completes after
  `prepare-pool --count 2`.
- **Risks:** live flakiness (Accessibility, app state); pool slots accumulate. Mitigation:
  the E2E is opt-in, uses a scratch project under `/tmp`, and reports the exit code.
- **Deferred:** model-list subcommand, non-blocking handoff.

---

## 12. Test plan

Every test must be able to fail for a named careless edit (test-writing skill). The normal
run needs no Accessibility and no live app; live dispatch is gated behind
`GEMINI_SUBAGENT_LIVE=1`.

**Unit (no app, no network):**

- `test_brief_template.py` -- the brief passes `check_result_quality` for the default
  acceptance and for an acceptance that names a real file; `TaskSpec.acceptance` is
  interpolated (no literal `<acceptance>` remains); an acceptance naming a missing file
  fails the gate; a test keyword in the acceptance without a digit in Verification fails.
  Fails on: changed status keyword, dropped section, changed acceptance heading, missing
  `DONE`, a broken placeholder, an activated numeric check.
- `test_gemini_core.py` -- `classify_exit` is total and matches section 7 (one case per code),
  including the exit-13 sub-classification (pool busy vs unconnected vs lock timeout vs
  app-closed vs pre-dispatch signal) and the exit-14 model branch; `select_model` maps
  `default` -> `""` and passes an explicit name through; `parse_result` reads
  `ok`/`partial`/`blocked` and fails on a missing file; `ensure_excluded` is idempotent and
  skips non-repos. Fails on: a swapped code mapping, a 13 cause classified as another, a
  model error reported as a send failure, a missing file treated as success, a duplicated
  exclude line.
- `test_extension_manifest.py` -- `package.json` declares `pi.extensions`; the entry file
  default-exports a function; `routing-rule.md` is non-empty. Fails on: a broken manifest
  or a missing export.

**Integration (fake CLI, no app):**

- `test_shim_rpc.py` -- spawn the shim with `PI_REAL_PI`/`GEMINI_APP_RUN_BIN` fakes; send a
  `prompt`; assert the full event sequence and the `get_last_assistant_text` text; assert
  the shim echoes the incoming request id; assert repeated `--append-system-prompt` with a
  file path and a literal both reach the brief in order; assert the `Task:` / `Task label:`
  split for both the no-phase `Task: Task label: agent 1\n\n<task>` and the phased form;
  assert a `--extension .../structured-output-extension.ts` arg (and the `-e`
  spelling) fails with the clear message;
  assert failure maps to `stopReason:"error"`; assert a non-prefixed `--model` execs the
  fake real pi; assert SIGTERM kills the fake CLI. Fails on: a missing event, a wrong
  completion marker, a non-echoed id, a file-or-literal regression, a leaked label in the
  task, a generic schema error, a pass-through that drops arguments, a leaked child.
- `test_gemini_core_run.py` -- with a fake CLI, `run()` returns the expected `Outcome` for
  exit codes 0, 13, 14 (model error), 16 and 124, including the partial result on 16/124
  and the switchable list on 14. Fails on: a code not classified, a model error losing its
  list, a partial read as complete.

**E2E (live, opt-in):**

- `GEMINI_SUBAGENT_LIVE=1 test_e2e_gemini_tool.py` -- one small read-only task in a scratch
  git repo under `/tmp`, driven through the `gemini` tool path; assert a valid `result.md`,
  `.gemini-task/` in `info/exclude`, and that no tracked file changed. Then a 2-wide
  fan-out after `prepare-pool --count 2`, asserting both agents complete.
- **What it proves:** the real parser contract, isolation and serialized dispatch.
- **How it can fail:** app not running, Accessibility missing, no pool slots, a template
  regression the unit test missed.

**Running.** Follow the test-running skill: one suite at a time, logs and generated files
under `/tmp/<task>/`, a generous ceiling with progress sampling, and a `git status` check
afterwards. The existing suite (113 tests in `test_gemini_app_run.py`, 13 in
`test_mcp_server.py`, 8 in `test_colab_mcp_bridge.py`) must keep passing; the new tests are
additive.

---

## 13. Open questions and trade-offs

Each has a recommendation and the cost of being wrong.

1. **RPC event contract (Phase 0).** *Recommendation:* record, do not assume; the design's
   section 3.3 is the hypothesis to test. *Cost if wrong:* the shim fails the first live workflow
   run; Phase 0 catches this before any user-facing work.
2. **Model list is not discoverable (`read-model` does not return `available_models`), and
   no tier value can select a model (section 6.1).** *Recommendation:* `model` is
   `default` or an explicit name validated by the CLI; defer a `list-models` subcommand.
   *Cost if wrong:* until `list-models` exists, the caller must already know a model name
   (or read it from a failed switch), so goal 4 is usable but not self-service. Adding the
   subcommand later is additive. The alternative -- keeping a `strong` value that writes
   `[方案]` -- was rejected because it would promise a selection the CLI does not perform.
3. **`direct` vs `deferred` exposure.** *Recommendation:* `direct` for discoverability
   (goal 3), measured in Phase 3. *Cost if wrong:* a few hundred tokens of always-on
   context; switching to `deferred` is a one-line change but weakens discoverability.
4. **Backend selection via a `geminidock/` model prefix.** *Recommendation:* keep it; it is
   per-call and role-agnostic. *Cost if wrong:* a collision with a future pi provider named
   `geminidock` (unlikely) or user confusion about a "model" that is really a backend; the
   README must state it plainly.
5. **Global `PI_BIN` scope.** Setting `PI_BIN` to the shim affects *every* workflow child in
   that pi process; the pass-through preserves pi behaviour, but the extra process hop and
   a mis-set `PI_REAL_PI` are risks. *Recommendation:* document `PI_REAL_PI`, default to
   `pi` on PATH, and test pass-through. *Cost if wrong:* non-Gemini workflows fail to start.
6. **Fan-out width vs pool slots.** *Recommendation:* preflight `pool-free` and recommend
   `concurrency <= free slots`. *Cost if wrong:* queued agents wait or exit 13; the run
   reports which, and the fix is `prepare-pool`.
7. **Isolation via `info/exclude` vs `.gitignore`.** *Recommendation:* `info/exclude`; it
   never touches tracked files. *Cost if wrong:* a user who wants the exclusion shared
   across clones must add it to `.gitignore` themselves.
8. **Security: the parent-folder grant is wider than the project.** *Recommendation:*
   state it in the tool description and README; rely on the brief plus user awareness.
   *Cost if wrong:* Gemini can read sibling projects under the mounted parent. This is the
   most consequential unmitigable risk in the design.
9. **Structured output (`schema`) is unsupported on the Gemini path.** The runner expects
   the child to call the injected `structured_output` tool and write a file
   [`rpc-agent.ts:240-245`, `:258-259`, read at `:210`]; the shim returns text. *Recommendation:* fail fast with
   a clear message (section 3.3), and defer support. *Cost if wrong:* a caller who needs a
   typed result must use a pi agent; supporting it later means mapping Gemini's output to
   the tool's JSON, which is a real feature, not glue.
10. **CLI vs the existing MCP server.** *Recommendation:* use the CLI directly; the MCP adds
   non-blocking handoff and concurrent `status`, which the shim does not need because the
   RPC runner already waits and reports progress. *Cost if wrong:* the interactive tool
   cannot poll a long dispatch without blocking the turn; the MCP remains available as a
   later swap behind the same core.
11. **A dedicated `gemini` role file.** *Recommendation:* not required; a role may set
    `model: geminidock/default` as an optional convenience. *Cost if wrong:* workflow users
    must type the model prefix at each call; adding the role later is additive.
12. **`.gemini-task/` location when the project is a linked worktree.** The shared
    repository exclude is written, not the worktree's. *Recommendation:* accept; it is the
    correct common exclude. *Cost if wrong:* a user who expected per-worktree excludes sees
    one shared entry; harmless.

---

## 14. Round 2 change log

Round 1's challenger raised three blockers and ten findings; all were verified against the
code and all are addressed as revisions (none is defended as wrong).

| Item | Verdict | Change |
|---|---|---|
| B1 `[方案]` does not select a model | confirmed | Section 6 rewritten: the marker is advisory telemetry; the `strong` tier is removed; `model` is `default` or an explicit name. |
| B2 `--append-system-prompt` may be literal text | confirmed | Section 3.3: replicate pi's file-or-literal rule (`resource-loader.js:114-127`); repeated flags; Phase 2 acceptance case. |
| B3 exit 13 is overloaded | confirmed | Section 7: six causes enumerated, sub-classification algorithm, signal-driven `aborted`. |
| F1 parser contract incomplete | confirmed | Section 4.1: file-existence and numeric-Verification checks added. |
| F2 the runner never sends `abort` | confirmed | Section 3.3: `abort` row removed; cancellation is signal-driven. |
| F3 invalid model exits 14 | confirmed | Section 6.1, 6.3, 7: code-14 model branch and switchable-list surface. |
| F4 `acceptance` unused | confirmed | Section 4.2: `<acceptance>` placeholder wired to `TaskSpec.acceptance`. |
| F5 `schema` unsupported | confirmed | Section 3.3, 13: fail fast with a clear message; support deferred. |
| F6 `Task:`/`Task label:` envelope | confirmed | Section 3.3: explicit split rule; Phase 2 acceptance case. |
| F7 fixture must echo ids | confirmed | Section 11 Phase 0: id-echoing is an acceptance condition. |
| F8 domain terms | confirmed | Section 1.4 glossary added; "editing" clarified as an in-task-dir copy. |
| F9 description size | confirmed | Section 9: short description, rule in guidelines, estimate lowered. |
| F10 pre-dispatch SIGTERM is 13 | confirmed | Section 3.3, 7: `aborted` forced when the shim was signalled. |
| N1 prepare-pool-slot line | fixed | `gemini-app-run:2299`. |
| N2 `re.IGNORECASE` | fixed | Section 4.1. |
| N3 import-by-path citation | fixed | `test_gemini_app_run.py:4635`, `:4660`. |
| N4 manifest path | fixed | Section 10: `./extensions/index.ts`. |

---

## 15. Round 3 change log

Round 2's challenger raised one blocker and six findings; all were verified against the
code and all are addressed as revisions.

| Item | Verdict | Change |
|---|---|---|
| B1 structured-output extension uses `--extension`, not `-e` | confirmed | Section 3.3: both spellings listed as ignored args; the fail-fast scan covers `-e` and `--extension`; Phase 2 case (c) updated. |
| F1 `model_readable` is stale/unimplementable | confirmed | Section 6.3: the dead probe/warning bullet replaced with a plain statement that the adapter does not probe; no `model_readable` field. |
| F2 repeated `--append-system-prompt` separator | confirmed | Section 3.3: join with `\n\n` (`agent-session.js:1434`). |
| F3 `Task label:` split ambiguity | confirmed | Section 3.3: split on the first delimiter only. |
| F4 exit-14 citation | fixed | Section 7: `gemini-app-run:2898`, `:2906`. |
| F5 `get_session_stats` reply needs `command` | confirmed | Section 3.3: reply carries `command:"get_session_stats"` and an id. |
| F6 Phase 0 omitted `--exclude-tools` | confirmed | Section 11 Phase 0: harness includes `--exclude-tools` (`rpc-agent.ts:239`). |

---

## 16. Round 4 change log

Round 3's challenger raised one blocker and three findings; all were verified against the
code and all are addressed as revisions.

| Item | Verdict | Change |
|---|---|---|
| B1 the label delimiter is absent in the no-phase case | confirmed | Section 3.3: the rule is now "first line starting with `Task label: `", not `\n\nTask label: `. The reproduced no-phase message (`Task: Task label: agent 1\n\n<task>`) is the primary Phase 2 fixture. |
| F1 `classify_exit` cannot see the signal | confirmed | Section 3.1: `signalled: bool = False` parameter; section 7 rule 1 says the shim decides and passes it. |
| F2 Phase 0 "records an abort" | confirmed | Section 11 Phase 0: the abort case calls `AbortController.abort()`, not an inbound record. |
| F3 model-state citation | fixed | Section 6.1: `:2438` computes the effective model, `:2468` records `requested_model_tier`, `:2470` the probed `model_tier`. |
