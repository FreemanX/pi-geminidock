---
name: gemini
description: "Use when a task can run unattended in the local Gemini.app agent - research, writing, documents, images, Google Workspace, shell, or scoped edits. Do NOT use for quick inline edits or commits."
metadata:
  author: FreemanX
  tags: [gemini, delegation, research, writing, images]
---

# Gemini as a tool

## Purpose

`gemini` runs one task in the local Gemini.app (Task mode) and returns the outcome. Gemini is
an agent, not a search API: one call in, one result out. It is not a peer to converse with at
length.

## Prerequisites

- Gemini.app is installed, signed in, and set to Task mode.
- macOS Accessibility is granted to the host app and to `gemini-ax-helper`.
- The project folder is linked in Gemini.app under Settings -> Tasks -> Connected Folders.
- The `gemini` tool is installed in pi.

## Instructions

Use the `gemini` tool to delegate work that runs unattended in Gemini.app. Call it once per
task with a brief, and read the outcome before acting on it.

### When to use it

Delegate to Gemini:

- **Research and reading**: live web research, source gathering, comparisons, long pages or
  documents, summarising, translation.
- **Writing**: reports, documents, long-form drafts, editing, brainstorming, creative writing.
- **Data and documents**: spreadsheets, logs, PDFs, databases, audio/video; charts; PDF
  (including forms and LaTeX), Word, Excel, PowerPoint, CSV, Markdown.
- **Interactive output**: standalone HTML or React apps, dashboards, calculators, reports.
- **Media**: image generation and editing, music composition, speech synthesis.
- **Google Workspace**: Gmail, Chat, Calendar, Tasks, Keep, Drive, Docs, Sheets, Slides,
  Photos, Contacts, NotebookLM, Maps.
- **This Mac**: shell commands, Python, and driving macOS apps through the UI.
- **Code review** over the linked folder, read-only.
- **Parallel work** that can run while you keep working.

### When not to use it

Keep this work on pi:

- Repository edits unless the user asks Gemini to edit with `edits: true`.
- Work needing this conversation's context or an immediate answer - a call takes minutes.

Local shell commands needing the network (such as `curl` or package installs) are blocked
without interactive approval; unattended web work goes through Google search instead.

### The session chat

Each pi session owns its own Gemini chats and runs up to 4 at once (never shared across pi
sessions). The first call opens a new chat (`chat <conv_id> (new chat for this session)`).
Later calls continue the most recent free chat (`(this session's chat)`), or open another chat
when busy so parallel calls fan out automatically.

Pass `new_chat: true` to open a fresh chat, or `chat` with an earlier id to continue that
specific chat; both wait for a free slot when 4 chats are running. Gone chats are replaced
automatically; a chat finishing its last turn is waited for, and one that stays busy returns
exit 18.

### Write a brief, not a query

Task mode has no system prompt, so all instruction travels in the brief. Put the goal in `task`
and acceptance criteria in `deliverable` (parsed by the quality gate). Write plainly, as to a
colleague - no fixed preamble, tool explanation, or restated ground rules.

### Read-only by default; edits only with `edits: true`

By default every delegation is read-only: a code review is a report, not a patch, and Gemini
leaves project files alone. Pass `edits: true` only for scoped coding tasks where Gemini should
modify project files; keep changes minimal, review the diff yourself, and never let Gemini push
(it may commit on a working branch when asked).

### Files it produces

The tool returns `result.md`, and Gemini can save artifacts beside it in `.gemini-task/<task_id>/`
(git-excluded):

- Ask for the artifact **by file name only** (e.g., chart.png, summary.csv), saved beside
  `result.md` in the task folder.
- **Never give a project path** (such as docs/chart.png or a repo-root path) as the save
  location in `task` or `deliverable` - task wording overrides the brief's ground rule and
  leaves stray files in the repository.
- **Read it straight from the path `result.md` names** (an image comes back as an image you can
  see).
- **Do not copy it into the project.**
- **Do not wrap task-folder artifact filenames in backticks inside `deliverable`** (write
  summary.csv, not `summary.csv`): the quality gate treats backticked filenames in
  `deliverable` (`.txt`, `.diff`, `.json`, `.csv`, `.md`, `.py`, `.sh`, `.swift`, `.yaml`,
  `.yml`, `.toml`) as mandatory files under the project root and will nudge Gemini to write
  there or downgrade the run to partial. Reserve backticks in `deliverable` for project files.

### Non-blocking runs with `background: true`

By default (`background: false`) the tool blocks until completion and streams progress updates.
Pass `background: true` to return right after dispatch (with task and chat ids, or a
dispatching note if the probe window expires); progress updates stop at handoff and the final
outcome arrives later as a follow-up message. Note that `background: true` avoids blocking the
pi turn, not the 15-minute CLI timeout.

- **Use `background: true`** when you can do other work while Gemini runs: several independent
  calls, a long research task you do not need to answer now, or a result you will collect
  later.
- **Keep the default blocking call** when you need the result to answer the user, or when you
  will read the diff right after an `edits: true` run.
- **Workflow children must keep `background: false`**: their turn ends on return, dropping
  follow-ups or killing the background task on shutdown.
- **Do not edit, test, or commit in the same working tree** while a `background: true` run
  with `edits: true` is active.

### Isolation: Gemini writes, the main agent reviews

List readable project-relative files or folders in `paths` (not shell globs). Treat `paths` as
an instruction, not a sandbox: **Gemini can run shell commands on this Mac, and the Gemini.app
grant is the linked folder (often a parent)**, so link the project itself for a sensitive repo.
Review every result (and diff from `edits: true`) and decide what to keep; with `edits: true`
Gemini may commit on the branch, and it never pushes. Task output lands under
`<project>/.gemini-task/<task_id>/`, git-excluded before dispatch. Ask the user before handing
Gemini destructive or irreversible actions (deleting files, sending messages, spending money).

### When Gemini is blocked

Gemini's environment may not provide every command, CLI or permission. When its result asks
for a command to be run, or reports a hard blocker (missing permission, missing tool, locked
file):

- A requested command: check what it does, run it yourself when it is safe, and continue the
  same chat with `chat` plus the command's output or exit status. Ask the user first if the
  command is destructive or beyond what they asked.
- A blocker the user owns: tell the user which permission or tool is missing and why it is
  needed.

### Model choice

Set `model` to pick a Gemini model; omit it (or pass default) for the app default or current UI
model. Model names are not discoverable; an unknown name fails with the switchable list.

### It is slow

One call can take minutes (15-minute CLI default). Do not retry casually or treat it as a fast
API.

### What the outcome means

The underlying CLI exit code maps like this:

- `0` done: read the result file and use its text.
- `2` bad arguments: caller error; fix the call.
- `10` no Accessibility: grant Accessibility to the host app and helper.
- `11` Gemini.app missing/unusable **or Mac locked**: if locked, unlock and retry; else start
  Gemini.app.
- `12` session or task-mode error: retry once, then report.
- `13` overloaded or unlinked: folder not linked, dispatch lock/phase timed out, or app closed.
  Read the message; do not blindly retry.
- `16` stopped without `DONE`: partial; read the partial result and continue in the same chat.
- `17` human confirmation pending: blocked; a card is waiting in Gemini.app. Answer it there,
  then call `gemini` again to continue the session chat.
- `18` chat busy or gone, or all 4 chats running: wait and retry, or pass `new_chat: true`.
- `19` session chat lost: pass `new_chat: true` to start a new chat.
- `124` overall timeout: partial; read the partial result and continue if needed.
- `130` interrupted: call cancelled; report it.

## Examples

Ask for a report in this session's chat:

```
task: Compare the two cache libraries and say which fits a 50-line CLI tool.
deliverable: A markdown table of pros, cons and a one-paragraph recommendation.
```

Ask for an image beside the result, then read it in place:

```
task: Draw a simple chart of the monthly downloads in docs/downloads.csv.
deliverable: A PNG file named chart.png saved beside result.md in the task folder (not a project path), 800x600 or larger, with labelled axes.
```

Start a new chat for an unrelated task in the same session:

```
task: Summarise the release notes into five bullets.
new_chat: true
```

Limit the readable paths and pick the model:

```
task: Review the notes in docs/ and say which claims are out of date.
deliverable: A markdown list of outdated claims with file and line references.
paths: ["docs"]
model: Neon
```

## Limitations

- One call runs one task; follow-ups go through the session chat, one call at a time.
- At most 4 chats of one session run at once; a busy chat cannot take another task.
- A running `background: true` task cannot be cancelled from pi: stop it in Gemini.app or end
  the pi session (shutdown kills the process group).
- Model names are not discoverable; an unknown name fails with the switchable list.
- Local shell commands needing the network are blocked without approval; web search is not.
- Gemini is not sandboxed: the linked folder grant is often a parent, and shell access follows
  the user's permissions. Its environment may still lack a command or a permission: it returns
  the command or blocker to you, and you run the command and send the output back with `chat`.
- pi sessions do not share chats: each new pi session starts with a new Gemini chat.

## Troubleshooting

- **Exit 13, "is not inside any linked parent directory"**: link the project (or a parent)
  under Settings -> Tasks -> Connected Folders in Gemini.app.
- **Exit 13, "timed out waiting for the dispatch lock"**: another dispatch held the lock too
  long. Retry the call.
- **Exit 11, "password lock" or "screen_locked"**: the Mac is locked. Unlock it and retry.
- **Exit 18**: the session's chat is busy/gone or all 4 chats are running. Wait and retry, or
  pass `new_chat: true`.
- **Gemini is waiting for a confirmation card** (command run, computer use): blocking calls
  surface it in the progress line; background calls stay quiet until exit 17 (blocked) arrives
  as a follow-up. Ask the user to click Allow in Gemini.app.
- **Unknown model name**: the message lists switchable models; pass one as `model`.
- **Gemini returned a command or a hard blocker**: run the command after a safety check and
  continue the chat with its output; a permission or tool the user must grant goes to the user.
- **The skill is not loaded**: force it with `/skill:gemini <task>`.
