---
name: gemini
description: Delegate work to the local Gemini.app agent through the `gemini` tool - research and fact-finding, long-form writing and editing, brainstorming and naming, log and stack-trace analysis, summarising, translation, data and document work (PDF, Word, Excel, PowerPoint, CSV), charts and interactive HTML reports, image generation and editing, music and speech, Google Workspace (Gmail, Calendar, Drive, Docs, Sheets, Slides), and read-only code review. It also runs local shell commands and Python on this Mac and can drive macOS apps through the UI. Use it for anything that can run unattended in the background; keep the repository's own code changes, tests and commits on pi.
---

# Gemini as a tool

`gemini` runs one task in the local Gemini.app (Task mode) and returns the outcome. Gemini is
an agent, not a search API. One call in, one result out; it is not a peer to converse with at
length.

## When to use it

Gemini runs unattended in the background and reaches far more than text. Delegate to it:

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
- **This Mac**: running shell commands and Python, and driving macOS apps through the UI
  (clicking, typing, screenshots).
- **Code review** over the linked folder, read-only.
- **Anything that can run in parallel** while you keep working.

## When not to use it

Keep this work on pi:

- Changes to the repository you are working in. The code, tests and commits stay with you, so
  they stay reviewable and the git history stays clean (see the isolation rule below).
- Anything that needs the context of this conversation, or an answer you need right now - a
  call takes minutes.

Gemini is a full agent on this Mac, not a text API: it has its own tools and works unattended.
One reach limit is worth knowing: a local shell command that needs the network - a direct
`curl`, a package download - is blocked without interactive approval, so unattended network
work goes through Google's own search instead. Search works without approval.

## Files it produces

The tool returns the text of `result.md`, but Gemini can also leave other files beside it. Ask
for a named artifact in the brief and it will write one: an image, a chart, a data file. The
result then names the path, and you read that path like any other file - an image comes back as
an image you can see. Those files sit under `.gemini-task/`, which is git-excluded, so **copy an
artifact you want to keep to a real path yourself**.

## Write a brief, not a query

Gemini.app Task mode has no system prompt, so all instruction must travel in the brief. Write
the goal into `task` and the acceptance into `deliverable`; the acceptance becomes the brief's
acceptance section, which the quality gate parses. A one-line query wastes a multi-minute
autonomous run and comes back shallow.

Write it the way you would ask a person. Gemini here is set up as a personal assistant, so say
what you want in plain words, the way you would to a colleague. Do not open with a fixed
preamble, do not explain what the tool is or how it works, and do not restate the ground rules -
the brief carries those itself. A sentence or two of real intent, with the detail that actually
matters, beats a bulleted spec.

## Review and report, never modify

A code review is a report, not a patch. Ask Gemini for findings, not for edits. If a task looks
like it needs a change, get the analysis and make the change yourself.

## Isolation: Gemini writes, the main agent commits

List what Gemini may read in `paths`; everything else is out of bounds. Treat that list as an
instruction, not a sandbox: **Gemini can run shell commands on this Mac, and the Gemini.app
grant is the linked folder, which is often a parent**, so it can reach well beyond the project.
Link the project itself instead of the parent for a sensitive repository. Treat everything
Gemini produces as input: read its result, decide what to keep, and do the copy, edit and commit
yourself. Never commit Gemini's files directly. Its output lands under
`<project>/.gemini-task/<task_id>/`, which the tool excludes from git before dispatch.

## Model choice

Set `model` to pick a Gemini model; with none, the app default or the current UI model applies.
Model names are not discoverable today, so pass a name you know: an unknown name fails and the
switchable list comes back in the message.

## It is slow

One call can take minutes (up to the CLI timeout, 15 minutes by default). Do not retry it
casually and do not treat it as a fast API: a second identical call usually just burns another
dispatch.

## What the outcome means

The tool returns a status and a message; the underlying CLI exit code maps like this:

- `0` done: read the result file and use its text.
- `2` bad arguments: a caller error; fix the call.
- `10` no Accessibility: tell the user to grant Accessibility to the host app and the helper.
- `11` Gemini.app missing or unusable, **or the Mac is locked**. Read the message: if it says
the screen is locked, ask the user to unlock it and retry the same call; otherwise tell them to
install or start Gemini.app.
- `12` session or task-mode error: retry once, then report it.
- `13` overloaded or unlinked: this one code covers several causes - folder not linked, an
  empty pool, all pool slots busy, a dispatch lock or phase timeout, or the app was closed.
  Read the message: for "not linked" ask the user to link the folder; for an empty pool or
  busy slots, provision slots (below) - every dispatch needs its own slot, so a fresh linked
  parent cannot dispatch until `prepare-pool` has run once. Do not blindly retry.
- `16` stopped without `DONE`: partial; read the partial result and continue in the same
  conversation if needed.
- `17` human confirmation pending: blocked; tell the user a card is waiting in Gemini.
- `124` overall timeout: partial; read the partial result and continue if needed.
- `130` interrupted: the call was cancelled; report it.

## Fan-out needs a pool first

Dispatch is serialized behind one lock, so N parallel calls are N queued dispatches. Before a
wide fan-out, create the slots:

```bash
gemini-app-run prepare-pool --dir <linked-parent> --count N
```

Keep the concurrency at or below the number of free slots. The tool's preflight reports the
free count in its outcome.

## Manual override

The model may not load this skill on its own. When you need it, force it with `/skill:gemini`.
