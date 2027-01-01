# pi-subagent: Gemini as a pi tool

`pi-subagent` gives the pi agent a `gemini` tool. The tool runs one task in the local
Gemini.app (Task mode) and returns the outcome, so pi can delegate reading-intensive or
generative work without any change to the workflow harness.

- **Tool** `gemini` - one call in, one result out.
- **Command** `/gemini` - send a task to Gemini by hand; loads the skill first.
- **Command** `/gemini-team` - run a task through the gemini-team workflow; loads the team
  skill and states that the user asked for the team.
- **Skill** `gemini` - when to use the tool, when not, and its limits.
- **Skill** `gemini-team` - the orchestration skill: the pi agent runs a request through a
  team of Gemini roles (consultant, executor, challenger, verifier). The role prompts live in
  `skills/gemini-team/roles/` and are forwarded to Gemini as part of the task.
- **Role** `gemini` - gives a workflow child the tool.

The design and the exact interfaces are in `docs/design-pi-subagent.md`.

## Install

Everything lives out of tree, so a pi update does not remove it. Copy the directory once, then
install each target.

| Target | What it is |
|---|---|
| `~/.local/share/geminidock/pi-subagent/` | A copy of this directory: the core, the `pi-gemini` CLI and the brief template. |
| `~/.local/bin/pi-gemini` | A symlink into the installed copy. |
| `~/.pi/agent/extensions/gemini-dock` | The extension that registers the `gemini` tool, `/gemini` and `/gemini-team`. |
| `~/.pi/agent/skills/gemini/SKILL.md` | The skill, in pi's own user skills directory. The main session and every workflow child discover it here. |
| `~/.pi/agent/skills/gemini-team/` | The team skill and its four role prompt files (`roles/*.md`). Any pi session discovers it here. |
| `~/.pi/agent/subagents/gemini.md` | The role for workflow children. |

`~/.pi/agent` is `<agentDir>`; substitute your own when pi runs with `--agent-dir`.

```bash
INSTALL=~/.local/share/geminidock/pi-subagent
mkdir -p "$INSTALL"
cp -R pi-subagent/. "$INSTALL/"

mkdir -p ~/.local/bin
ln -sf "$INSTALL/pi-gemini" ~/.local/bin/pi-gemini

mkdir -p ~/.pi/agent/extensions/gemini-dock
cp -R pi-subagent/extensions/. ~/.pi/agent/extensions/gemini-dock/

mkdir -p ~/.pi/agent/skills/gemini ~/.pi/agent/skills/gemini-team ~/.pi/agent/subagents
cp pi-subagent/skills/gemini/SKILL.md ~/.pi/agent/skills/gemini/SKILL.md
cp -R pi-subagent/skills/gemini-team/. ~/.pi/agent/skills/gemini-team/
cp pi-subagent/role/gemini.md ~/.pi/agent/subagents/gemini.md
```

The extension can also be installed as a pi package instead of a copy.

## Usage

The agent calls the `gemini` tool; the user can call `/gemini <task>`. Both run one Gemini task
and return the outcome. A workflow child gets the tool through the `gemini` role:

```
const review = await agent("Review the auth module for correctness.", { role: "gemini" });
```

The tool takes eight parameters: `task` (the goal, a brief), `deliverable` (the acceptance),
`paths` (what Gemini may read), `model` (`default` or a Gemini model name), `new_chat`
(start a fresh chat instead of continuing this session's), `chat` (continue a specific chat id
of this session), `edits` (let Gemini change project files; read-only by default), and
`background` (return right after dispatch and deliver the finished outcome later as a follow-up
message; default `false`).

Give Gemini a brief, not a one-line query: it is an autonomous agent and plans its own steps.

It can also leave files beside its result. Ask for a named artifact by file name only (never a
project path) - an image, a chart, a data file - and do not wrap task-folder artifact filenames
in backticks inside `deliverable` (the quality gate treats backticked filenames there as
mandatory project-root files). Artifacts land under `.gemini-task/<task_id>/`, which is
git-excluded; read them straight from the path the result names (an image comes back as an
image you can see), without copying them into the project.
Set `model` to pick a Gemini model; with no model, the app default (`GEMINI_APP_DEFAULT_MODEL`)
or the current UI model applies. Model names are not discoverable today, so pass a name you
know; an unknown name fails and the switchable list comes back in the message.

By default Gemini leaves project files alone; with `edits: true` it may make scoped changes in
the project and commit on a working branch when asked, but it never pushes. Either way, treat
the result as input: review it (and any diff) and decide what to keep: **Gemini writes, the
main agent reviews.**

## Session chats

A pi session owns its own Gemini chats and runs up to **4 at the same time**. The first call in
a session opens a new chat and the outcome names it (`chat <conv_id> (new chat for this
session)`). A later call continues the most recently used chat that is free and the outcome
says `(this session's chat)`; when that chat is busy, the call opens another one, so parallel
calls fan out across chats with no extra argument. Chats are never reused across pi sessions.

Pass `chat` with an id from an earlier outcome to continue that specific chat, or `new_chat: true`
to open a fresh chat for an unrelated task; both wait for a free slot when 4 chats are already running. A fifth parallel call waits for one of the 4 to finish (10 s polls,
up to five minutes), then reports exit 18 if the wait expires.

Right after a task writes `DONE`, its chat can still be finishing the turn for a minute or
two. A lone follow-up waits for that (10 s polls, up to three minutes) instead of losing the
context; a parallel call moves to another chat. A chat that is gone is forgotten and replaced
by a new chat.

**Focus.** Opening a new chat goes through Gemini.app's folder menu, so the app briefly takes
focus (the helper snapshots the desktop, restores the previous app and its focused element
right after the menu closes). Continuing an existing chat runs in the background and does not
take focus.

The store lives in `<state-dir>/pi_sessions.json` (`GEMINI_APP_RUN_STATE_DIR`, default
`/tmp/gemini-app-run-state`): `{"sessions": {session_id: {"chats": [{conv_id, updated,
busy_pid}, ...]}}}`. A session remembers its 8 most recent chats. Delete the file or an entry
to forget a binding.

## `/gemini` and the skill

`/gemini <task>` sends the turn as `/skill:gemini ...` with prompt expansion on, so the skill
body is in context before the agent writes the brief. Without the command, the tool
description and the skill frontmatter are what make the agent reach for the skill; if it
does not, `/skill:gemini <task>` forces it.

## Confirmation cards

Gemini sometimes asks for confirmation before a command run or a computer-use action. While a
card is open, the running call's progress line in pi says so (`waiting for confirmation`);
answer the card in Gemini.app and the task continues. If it is still open after five minutes
the call stops and returns `blocked` (exit 17) with a message saying so. A tool-run card ("Do
you want to run ...?") is pressed automatically; other cards wait for the user.

## Gemini.app restarts

`gemini-app-run` restarts Gemini.app when it is measurably slow, and - by default - when its
uptime passes 20 hours with no busy conversation. The pi tool turns the uptime rule off
(`GEMINI_APP_MAX_UPTIME_SECS` is set high for its dispatches), so a pi call never quits the
app just because it has been open for a long time. Slow-app recovery stays on. Set
`GEMINI_APP_MAX_UPTIME_SECS` yourself to override.

## Team skill

`gemini-team` is a general-purpose orchestration skill for the pi agent, not tied to this
repository. The user runs `/gemini-team <task>` to start it; the command loads the skill and
tells the agent the user deliberately asked for the team workflow. The skill can also be
loaded on its own with `/skill:gemini-team` or by the model when a task fits. It tells pi how to run a request through up to four Gemini chats: a **consultant**
(research, designs, plans), an **executor** (builds the deliverable), a **challenger** (grills
plans and reviews deliverables) and a **verifier** (checks the deliverable against the
specification). The skill also ships the four role prompts; pi reads the prompt for a role and
sends it to Gemini as the start of the task, because Gemini has no system prompt and sees no
skills of its own.

Installed under `~/.pi/agent/skills/gemini-team/`, any pi session can use it. Nothing in the
skill is repo-specific; it points roles at the user's own project and conventions.

## Context cost

The extension is always-on context. Measured in the same session against a clean baseline (at
five parameters, before `chat`, `edits`, and `background` were added), the `gemini` tool and
the `/gemini` command added **321 prompt tokens** (3053 with, 2732 without). The skill adds
only its frontmatter, because its body is read on demand. With eight parameters, total
always-on cost is estimated at roughly **290-440 tokens** (`~240-360` for the tool schema plus
`~50-80` for the skill frontmatter).

## Security caveat

Gemini runs as a full agent on this Mac, and it is **not sandboxed**:

- The Gemini.app grant is the **linked folder**, and the setup guidance is to link a *parent* so
  all its children work, so it can read sibling projects.
- **It can run shell commands as you.** Verified: an unattended task returned real `uname` and
  `sw_vers` output. It can also drive macOS apps through the UI.

So delegating to Gemini is delegating to a shell with your permissions. The layers below protect
the repository and the review workflow, **not the machine**:

1. The brief names the allowed `paths` and asks Gemini to stop and report rather than reach
   outside them.
2. The brief tells it to leave the project's own files alone and to put what it produces in the
   task directory.
3. The default acceptance asks every claim to be backed by a file in the project.
4. Link the **project** instead of the parent to narrow the *folder* grant to exactly that
   folder: `gemini-app-run resolve-mount --dir <project>` then returns `exact`. This does not
   narrow shell access. The cost is one Connected-Folder entry and one pool per project.

## Pool provisioning (CLI use)

The pi tool does not need a pool: each session chat is opened with `--new-chat`. The pool
still matters for `gemini-app-run` called by hand: a linked parent with no free conversation
slot cannot dispatch without `--allow-folder-menu`, because building a slot opens the
Connected-Folder menu and steals focus, so dispatch refuses and exits 13. Create slots up
front, and keep the concurrency at or below the free count:

```bash
gemini-app-run prepare-pool --dir <linked-parent> --count N
```

Dispatch is also serialized behind one lock, so a wide fan-out is a queued fan-out: N calls
dispatch in sequence, then run with as much concurrency as one GUI app provides.

**The pool keeps at most 3 idle conversations per mount by default** (`MAX_IDLE_CONVS_PER_MOUNT`),
and prunes extras on every write. `idle` is not the same as free: a used conversation stays
reserved to its original owner for 2 hours before it returns. Raise the cap in the environment
pi runs in, then provision again:

```bash
export GEMINI_APP_RUN_MAX_IDLE_PER_MOUNT=5
```

The cap exists for a reason: dispatch scans reuse candidates one at a time, and a large pool
once held the dispatch lock for 30 minutes. Dispatch also checks at most 3 candidates, so extra
slots buy concurrency for running tasks, not faster dispatch. The default of 3 is a good place
to stay unless you need more than 3 tasks running in Gemini at once.

Pool slots are real conversations in the Gemini sidebar and accumulate; the reuse engine leaves
your own normal chats alone.

## Manual override

The model may not load the skill on its own. Force it with `/skill:gemini <task>`; `/gemini
<task>` already does this.

## Tests

```bash
cd pi-subagent && PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -B -m unittest discover -s tests -t tests
node pi-subagent/tests/test_extension_harness.mjs
```

No test touches Gemini.app: the CLI is shadowed by a fake. The harness also checks skill YAML
frontmatter, non-blocking `background: true` dispatch and follow-up delivery, and that the
skill names every tool parameter and no other argument.
