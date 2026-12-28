# pi-subagent: Gemini as a pi tool

`pi-subagent` gives the pi agent a `gemini` tool. The tool runs one task in the local
Gemini.app (Task mode) and returns the outcome, so pi can delegate reading-intensive or
generative work without any change to the workflow harness.

- **Tool** `gemini` - one call in, one result out.
- **Command** `/gemini` - send a task to Gemini by hand.
- **Skill** `gemini` - when to use the tool, when not, and its limits.
- **Role** `gemini` - gives a workflow child the tool.

The design and the exact interfaces are in `docs/design-pi-subagent.md`.

## Install

Everything lives out of tree, so a pi update does not remove it. Copy the directory once, then
install each target.

| Target | What it is |
|---|---|
| `~/.local/share/geminidock/pi-subagent/` | A copy of this directory: the core, the `pi-gemini` CLI and the brief template. |
| `~/.local/bin/pi-gemini` | A symlink into the installed copy. |
| `~/.pi/agent/extensions/gemini-dock` | The extension that registers the `gemini` tool and `/gemini`. |
| `~/.pi/agent/skills/gemini/SKILL.md` | The skill, in pi's own user skills directory. The main session and every workflow child discover it here. |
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

mkdir -p ~/.pi/agent/skills/gemini ~/.pi/agent/subagents
cp pi-subagent/skills/gemini/SKILL.md ~/.pi/agent/skills/gemini/SKILL.md
cp pi-subagent/role/gemini.md ~/.pi/agent/subagents/gemini.md
```

The extension can also be installed as a pi package instead of a copy.

## Usage

The agent calls the `gemini` tool; the user can call `/gemini <task>`. Both run one Gemini task
and return the outcome. A workflow child gets the tool through the `gemini` role:

```
const review = await agent("Review the auth module for correctness.", { role: "gemini" });
```

Give Gemini a brief, not a one-line query: it is an autonomous agent and plans its own steps.

It can also leave files beside its result. Ask for a named artifact in the brief - an image, a
chart, a data file - and the result names the path; read it like any other file, and an image
comes back as an image you can see. Artifacts land under `.gemini-task/`, which is git-excluded,
so copy one out to a real path if you want to keep it.
Set `model` to pick a Gemini model; with no model, the app default (`GEMINI_APP_DEFAULT_MODEL`)
or the current UI model applies. Model names are not discoverable today, so pass a name you
know; an unknown name fails and the switchable list comes back in the message.

Treat the result as input. Read it, decide what to keep, and do the copy, edit and commit
yourself: **Gemini writes, the main agent commits.**

## Context cost

The extension is always-on context. Measured in the same session against a clean baseline, the
`gemini` tool and the `/gemini` command add **250 prompt tokens** (2986 with, 2736 without). The
skill adds only its frontmatter, because its body is read on demand. Total always-on cost is
therefore roughly 310-330 tokens, inside the design's 250-380 estimate.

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

## Pool provisioning

**Provision before the first dispatch.** A linked parent with no free conversation slot cannot
dispatch at all: building a slot opens the Connected-Folder menu and steals focus, so dispatch
refuses by default and exits 13. A dispatch then consumes its slot, so the pool can empty
again. Create slots up front, and keep the concurrency at or below the free count:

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

The model may not load the skill on its own. Force it with `/skill:gemini`.
