---
name: gemini
description: Use when a task can run unattended in the local Gemini.app agent - research, writing, documents, images, Google Workspace, shell, or scoped edits (with edits: true). Do NOT use for quick inline edits or git commits.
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
- macOS Accessibility is granted to the host app and to the AX helper (`gemini-ax-helper`).
- The project folder is linked in Gemini.app under Settings -> Tasks -> Connected Folders.
- The `gemini` tool is installed in pi.

## Instructions

Use the `gemini` tool to delegate work that runs unattended in the background. Call it once per
task with a brief, and read the outcome before you act on it.

### When to use it

Delegate to Gemini:

- **Research and reading**: live web research, source gathering, fact-finding, comparisons,
  reading long pages or documents, summarising, translation.
- **Writing**: reports, documents, long-form drafts and editing, brainstorming, naming,
  creative writing.
- **Data and documents**: analysing spreadsheets, logs, PDFs, databases, audio or video;
  building charts; producing or converting PDF (including filling forms and LaTeX), Word,
  Excel, PowerPoint, CSV and Markdown.
- **Interactive output**: standalone HTML or React apps, dashboards, calculators, reports.
- **Media**: generating and editing images; composing music; synthesising speech.
- **Google Workspace**: Gmail and Chat, Calendar, Tasks and Keep, Drive, Docs, Sheets, Slides,
  Photos, Contacts, NotebookLM and Maps.
- **This Mac**: running shell commands and Python, and driving macOS apps through the UI.
- **Code review** over the linked folder, read-only.
- **Anything that can run in parallel** while you keep working.

### When not to use it

Keep this work on pi:

- Changes to the repository you are working in, unless the user asks Gemini to make them. The
  code, tests and commits stay with you, so they stay reviewable and the git history stays
  clean; with `edits: true` Gemini may change project files, and you still review and commit.
- Anything that needs the context of this conversation, or an answer you need right now - a
  call takes minutes.

Gemini is a full agent on this Mac, not a text API: it has its own tools and works unattended.
A local shell command that needs the network - a direct `curl`, a package download - is blocked
without interactive approval, so unattended network work goes through Google's own search
instead. Search works without approval.

### The session chat

A pi session owns its own Gemini chats and runs up to 4 of them at the same time. The first
call in a session opens a new chat and the outcome names it: `chat <conv_id> (new chat for this
session)`. A later call continues the most recently used chat that is free; the outcome then
says `(this session's chat)`. When the chat is busy the call opens another one, so parallel
calls fan out across chats without an extra argument. A chat is never reused across pi
sessions.

Pass `new_chat: true` to open a fresh chat for a task unrelated to the previous one; it waits
for a free slot when 4 chats are already running. Pass `chat` with an id from an earlier
outcome to continue that chat instead of the most recent free one. A chat that is gone is
replaced automatically; a chat that is still finishing its last turn is waited for, and only a
chat that stays busy comes back as exit 18.

### Write a brief, not a query

Gemini.app Task mode has no system prompt, so all instruction must travel in the brief. Write
the goal into `task` and the acceptance into `deliverable`; the acceptance becomes the brief's
acceptance section, which the quality gate parses. A one-line query wastes a multi-minute
autonomous run and comes back shallow.

Write it the way you would ask a person. Gemini here is set up as a personal assistant, so say
what you want in plain words, the way you would to a colleague. Do not open with a fixed
preamble, do not explain what the tool is or how it works, and do not restate the ground rules -
the brief carries those itself. A sentence or two of real intent, with the detail that actually
matters, beats a bulleted spec.

### Changing project files

By default the brief tells Gemini to leave the project's own files alone and put what it
produces in the task folder. Pass `edits: true` for a coding task: Gemini may then change
files in the project, keeps the change minimal, and does not commit. Read the diff before you
keep it.

### Files it produces

The tool returns the text of `result.md`, but Gemini can also leave other files beside it. Ask
for a named artifact in the brief and it will write one: an image, a chart, a data file. The
result then names the path, and you read that path like any other file - an image comes back as
an image you can see. Those files sit under `.gemini-task/<task_id>/`, which is git-excluded.
Read them straight from the path the result names; do not copy them into the project.

### Review and report; edits only with `edits: true`

By default a delegation is read-only: a code review is a report, not a patch, and Gemini leaves
project files alone. Pass `edits: true` only when you explicitly want Gemini to edit project
files for a coding task, and still review the diff yourself.

### Isolation: Gemini writes, the main agent commits

List what Gemini may read in `paths`; everything else is out of bounds. Phrase `paths` as a
short list of project-relative folders or files, not shell globs; list only what the task
needs. Treat that list as an instruction, not a sandbox: **Gemini can run shell commands on this Mac, and the Gemini.app
grant is the linked folder, which is often a parent**, so it can reach well beyond the project.
Link the project itself instead of the parent for a sensitive repository. Treat everything
Gemini produces as input: read its result (and any diff when `edits: true` was set), decide
what to keep, and handle git commits yourself. Never let Gemini commit or push. Its task
output lands under `<project>/.gemini-task/<task_id>/`, which the tool excludes from git
before dispatch.

Ask the user before you hand Gemini anything destructive or irreversible: deleting or
overwriting files, sending mail or messages, or spending money. Gemini works unattended and
does not ask for confirmation itself.

### Model choice

Set `model` to pick a Gemini model; with none, the app default or the current UI model applies.
Model names are not discoverable today, so pass a name you know: an unknown name fails and the
switchable list comes back in the message.

### It is slow

One call can take minutes (up to the CLI timeout, 15 minutes by default). Do not retry it
casually and do not treat it as a fast API: a second identical call usually just burns another
dispatch.

### What the outcome means

The tool returns a status and a message; the underlying CLI exit code maps like this:

- `0` done: read the result file and use its text.
- `2` bad arguments: a caller error; fix the call.
- `10` no Accessibility: tell the user to grant Accessibility to the host app and the helper.
- `11` Gemini.app missing or unusable, **or the Mac is locked**. Read the message: if it says
  the screen is locked, ask the user to unlock it and retry the same call; otherwise tell them
  to install or start Gemini.app.
- `12` session or task-mode error: retry once, then report it.
- `13` overloaded or unlinked: the folder is not linked, the dispatch lock or phase timed out,
  or the app was closed. Read the message; do not blindly retry.
- `16` stopped without `DONE`: partial; read the partial result and continue in the same
  conversation if needed.
- `17` human confirmation pending: blocked; a card is waiting in Gemini.app. Tell the user to
  answer it there, then call gemini again - the session chat continues.
- `18` the session's chat is busy or gone, or all 4 chats of the session are running: a gone
  chat is replaced once; a busy chat was waited for; pass `new_chat: true` or wait and retry.
- `19` the session's chat was lost: pass `new_chat: true` to start a new chat.
- `124` overall timeout: partial; read the partial result and continue if needed.
- `130` interrupted: the call was cancelled; report it.

## Examples

Ask for a report in this session's chat:

```
task: Compare the two cache libraries and say which fits a 50-line CLI tool.
deliverable: A markdown table of pros, cons and a one-paragraph recommendation.
```

Ask for an image beside the result, then read it in place:

```
task: Draw a simple chart of the monthly downloads in docs/downloads.csv.
deliverable: A PNG file named chart.png, 800x600 or larger, with labelled axes.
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

- One call runs one task; it is not an interactive chat. Follow-ups go through the session chat,
  one call at a time.
- A chat that is still running a task cannot take another one: the call takes another chat,
  opens a new one, or waits for a slot. At most 4 chats of one session run at once.
- Model names are not discoverable; an unknown name fails with the switchable list.
- A local shell command that needs the network is blocked without approval; web search is not.
- Gemini is not sandboxed: the linked folder grant is often a parent, and shell access follows
  the user's permissions.
- pi sessions do not share chats: every new pi session starts with a new Gemini chat.

## Troubleshooting

- **Exit 13, "is not inside any linked parent directory"**: the folder is not linked in
  Gemini.app. Link the project (or a parent) under Settings -> Tasks -> Connected Folders.
- **Exit 13, "timed out waiting for the dispatch lock"**: another dispatch held the lock too
  long. Retry the call.
- **Exit 11, "password lock" or "screen_locked"**: the Mac is locked. Unlock it and retry the
  same call.
- **Exit 18**: the session's chat is still running or was deleted, or all 4 chats are busy.
  Wait for one to finish and retry, or pass `new_chat: true`.
- **Gemini is waiting for a confirmation card** (a command run, computer use): the running
  call says so in its progress line. Ask the user to click Allow in Gemini.app; the call
  continues once they do, and stops with exit 17 if they do not.
- **Unknown model name**: the message lists the models the app can switch to; pass one of them
  as `model`.
- **The skill is not loaded**: force it with `/skill:gemini <task>`.
