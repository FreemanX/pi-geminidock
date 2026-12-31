---
name: gemini-team
description: Use when a feature, fix or review is built by a team of local Gemini.app agents - planner, reviewer, coder, tester. For the pi agent only. Do NOT use for a single delegation.
metadata:
  author: FreemanX
  tags: [gemini, team, orchestration, review, testing]
---

# Gemini team

**For the pi agent only.** The four roles are Gemini chats that pi drives; Gemini does not run
this skill, and no other agent needs it.

## Purpose

Run one feature, fix or review through four local Gemini.app agents instead of one: a planner
writes the design and the plan, a reviewer challenges both the plan and the code, a coder
implements, and a tester checks the result against the specification. The pi agent in the
session is the orchestrator: it analyzes the request, writes the briefs, calls the `gemini` tool,
carries results between the roles, tracks the review rounds, verifies and commits.

## Prerequisites

- The `gemini` tool works in this session; the `gemini` skill covers it.
- The repository is on a branch for the change, so the coder edits the working tree and nothing
  lands on the main branch by accident.
- A request with a checkable outcome exists.

## Instructions

Keep four chats, one per role, and address them with `chat`:

- **planner** - the design and the implementation plan.
- **reviewer** - the challenger: grills the plan, then the code.
- **coder** - writes the code with `edits: true`.
- **tester** - designs and runs the tests from the specification alone.

Start each role's chat once with `new_chat: true` and keep the chat id from the outcome; pass
`chat: <id>` on every later call to that role. Pass `edits: true` only for the coder. Put what
the role must produce in `deliverable`: it becomes the brief's acceptance section, which the
quality gate parses. For long or parallel roles you may pass `background: true` so the turn
does not block, but **never edit, test, or commit in the same working tree while a
`background: true` + `edits: true` coder run is active**.

### 1. Brief the planner

Analyze the request, then call `gemini` with `new_chat: true` for the planner. Ask for the
design, the implementation plan, the files it touches and acceptance criteria a tester can check
without reading the code. Put the acceptance criteria in `deliverable`.

### 2. Grill the plan

Send the planner's answer to the reviewer chat (`new_chat: true` on its first call). The reviewer
challenges it: ambiguous terms, unstated assumptions, missing failure cases, scope creep. Ask for
numbered findings, each with a severity and the fix it wants, or an explicit sign-off.

Relay the findings to the planner with `chat: <planner id>`, take the revised plan back to the
reviewer with `chat: <reviewer id>`, and repeat until the reviewer signs off or five exchanges
have passed. At five, stop and report the open findings to the user.

### 3. Let the coder build

Send the signed-off plan to the coder chat with `edits: true` and `new_chat: true` on its first
call. The coder changes files in the project, keeps the change minimal, and commits its work on
the branch; it does not push. Ask for a short summary of what changed and which files.

**Timeouts for large briefs:** The `gemini` tool has no timeout parameter and uses the CLI's
**15-minute default** (`--timeout-min 15`). For a large coding brief, either split the work
into sequential turns on the same coder chat (`chat: <coder id>`) when using the tool, or pass
a larger `--timeout-min` (e.g., 25-30) when driving `pi-gemini run` via the CLI.

### 4. Grill the code

Collect the diff with `git diff main...HEAD` and `git status --short` (new files do not appear in
`git diff`), and send it with the signed-off plan to the reviewer with `chat: <reviewer id>`. The reviewer
checks two axes: standards (the repository's documented conventions and the code-smell baseline)
and spec (the diff does what the plan asked, nothing more). Findings come back numbered with
severities; relay them to the coder with `chat: <coder id>` and repeat until the reviewer signs
off or five exchanges have passed.

### 5. Test against the specification

Once the reviewer signs off, call the tester with `new_chat: true`. Give it only the
specification, the design and the commands that run the tests - not the diff and not the code.
The tester writes end-to-end or integration tests from the requirements, runs them, and reports
each requirement as passed or failed with evidence.

If a test fails, send the failure to the coder with `chat: <coder id>`, take the fix back to the
tester with `chat: <tester id>`, and repeat, at most five fix rounds. A fix that changes
behaviour goes back to the reviewer first. At five rounds, stop and report the failing
requirements to the user.

### 6. Check docs against the code

After Step 5 passes and before opening a pull request, verify the repository's README, design
docs, and skill texts match the latest code on **parameters, defaults, commands, and limits**.
In this repository, check:

- `README.md`
- `pi-subagent/README.md`
- `docs/design-pi-subagent.md`
- `pi-subagent/skills/gemini/SKILL.md`
- `.agents/skills/gemini-team/SKILL.md`

If any doc is stale, send the doc fixes to the coder (`chat: <coder id>`, `edits: true`),
re-run the test suites, and record `Docs:` in the Step 7 report.

### 7. Finish through a pull request

Commits are free: the coder commits as it works. The finished branch goes through a pull
request and is squash-merged.

When the reviewer has signed off, the tester reports every requirement passed, and the doc check
is clean, push the branch (`git push -u origin <branch>`), open a pull request to `main`
(`gh pr create --base main --head <branch> --title ... --body ...`), and squash-merge it
(`gh pr merge --squash --delete-branch`). Report to the user in this shape:

- the plan in one paragraph;
- the review rounds: how many for the plan and for the code, and what the last one changed;
- the tests the tester ran and their result;
- the doc check result (`Docs:`);
- the pull request number and the squash commit.

```
Report: <one paragraph>. Plan review: 2 rounds, the last added a rollback case.
Code review: 1 round, sign-off. Tests: 6 requirements, all passed. Docs: verified in sync.
PR #12, squash commit abc1234.
```

## Examples

Start the planner for a small feature:

```
gemini(task: "Design a chats subcommand that lists a session's chats with ids and ages.",
       deliverable: "Design, plan, files touched, acceptance criteria a tester can check.",
       new_chat: true)
```

Continue the planner with the reviewer's findings:

```
gemini(task: "The reviewer raised findings 1-3: ... Revise the plan and say what changed.",
       chat: "sidebar.conversation.c_1234")
```

Ask the coder to implement the signed-off plan:

```
gemini(task: "Implement the signed-off plan for the chats subcommand.",
       deliverable: "The change is in the working tree; the test suites pass.",
       edits: true, new_chat: true)
```

Send a coder fix back for review after a failed test:

```
gemini(task: "The tester found: the chats command omits the newest chat. Fix it.",
       deliverable: "The failure is fixed and the suites pass.",
       chat: "sidebar.conversation.c_5678", edits: true)
```

Ask the reviewer to grill the plan, then the code:

```
gemini(task: "Grill this plan: <plan>. List numbered findings with a severity and the fix
each one needs, or sign off.",
       deliverable: "Numbered findings with severities, or an explicit sign-off.",
       chat: "sidebar.conversation.c_9012")
```

Ask the tester to verify against the specification only:

```
gemini(task: "Write end-to-end tests for the chats subcommand from these requirements only:
... Run them with: python3 -m unittest discover -s pi-subagent/tests -t pi-subagent/tests",
       deliverable: "Each requirement passed or failed with evidence.",
       new_chat: true)
```

## Limitations

- The reviewer and the coder stop after five exchanges; the orchestrator reports to the user
  instead of looping.
- Each role is a Gemini chat, not a separate agent: the orchestrator relays every message.
- Gemini is not sandboxed: the coder can change any file the linked folder reaches, so the
  orchestrator reads the diff before the pull request is merged.
- Do not edit, test, or commit in the same working tree while a `background: true` +
  `edits: true` coder run is active.
- The coder commits on the branch as it works; the branch is squash-merged through a pull
  request, so the history on main stays one commit per change.
- Opening a new chat takes a few seconds and briefly takes focus (the folder menu).
- A confirmation card from Gemini pauses the role until the user answers it in the app.

## Troubleshooting

- **A role answers out of context**: the `chat` id was wrong or the chat is gone; open a new chat
  for that role and restate the context.
- **The reviewer never signs off**: after five rounds, stop and report the open findings.
- **The coder edited the wrong place**: the brief names the repository; check `git status` and
  the diff before committing.
- **The tester reads the code**: its brief must carry the specification and the test commands
  only; restart it with a fresh chat.
- **The tester-fix loop stalls**: after five fix rounds, stop and report the failing
  requirements to the user.
- **Exit 17 (blocked)**: a confirmation card is open in Gemini.app; ask the user to answer it,
  then continue the same chat with `chat`.
- **Exit 124 (overall timeout)**: `gemini-app-run` auto-extends active runs up to 3x (45 min)
  and on exit 124 hands back a **partial** `result.md`. Read the partial `result.md` and
  continue the remaining work on the same `chat` id rather than discarding progress, or split
  the remaining work / raise `--timeout-min` on the CLI.
