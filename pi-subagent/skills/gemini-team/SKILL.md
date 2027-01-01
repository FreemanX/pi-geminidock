---
name: gemini-team
description: "Use when a task is designed, built or reviewed by a team of local Gemini.app agents - consultant, executor, challenger, verifier. For the pi agent only. Do NOT use for a single delegation."
metadata:
  author: FreemanX
  tags: [gemini, team, orchestration, review, testing]
---

# Gemini team

**For the pi agent only.** The four roles are Gemini chats that pi drives; Gemini does not run
this skill.

## When this skill is loaded

The user asked for the gemini-team workflow (often by invoking `/gemini-team`). This request
is the team's work: do not do the work yourself, and do not switch to another delegation tool
or agent workflow. Read the role files and the gemini skill, then dispatch the first role.

## Purpose

Run a request through a team of local Gemini.app agents instead of one: a consultant designs
and plans, an executor produces the deliverable, a challenger grills the design and reviews
the deliverable, and a verifier checks the deliverable against the specification. The pi agent
is the orchestrator: it briefs each role, routes the results, keeps the team on track, and
delivers the signed-off work to the user.

## Prerequisites

- The `gemini` tool works in this session; the `gemini` skill covers the tool itself.
- The role prompt files sit in `roles/` beside this file: `roles/consultant.md`,
  `roles/executor.md`, `roles/challenger.md`, `roles/verifier.md`.
- A request exists; it may be as small as one image or as large as a feature.

## Instructions

Gemini shares no memory with pi and has no system prompt: it sees only the text you send in
`task` and `deliverable`. Every call must therefore carry the role prompt, the context
(project, files, conventions, the specification or plan the role works from) and the request
itself.

### Call a role

1. Read the role's prompt file once, from this skill's directory.
2. Put it at the start of `task`, then the context, then the request. Put what the role must
   hand back in `deliverable`.
3. Start each role's chat with `new_chat: true`; keep the chat id from the outcome and pass
   `chat: <id>` on every later call to that role. Keep a small table of role chats.
4. Pass `edits: true` only for the executor, and only when it must change files in the
   project. Pass `paths` for what it may read.
5. If pi has review skills, repo standards or other context the role should follow, paste the
   text into the prompt: Gemini does not see pi's skills or harness.
6. When two roles can run at once, pass `background: true` on both and collect both follow-up
   messages before routing the results. Keep the blocking call when the next step needs the
   result immediately - the challenger grill and the executor both do.

### The four roles

- **consultant** (`roles/consultant.md`) - deep research, brainstorming, designs and plans:
  options, a recommendation, steps, acceptance criteria, risks, open questions.
- **executor** (`roles/executor.md`) - execute the plan or the request: write code, draft
  docs, produce images, charts, spreadsheets, documents. Reports what it made and how it
  checked it.
- **challenger** (`roles/challenger.md`) - grills designs and plans (all questions at once,
  numbered, with severity and a verdict) and reviews deliverables against the specification
  and the standards in the request.
- **verifier** (`roles/verifier.md`) - independently checks the deliverable against the
  specification, as the user would: test cases, run them, pass or fail with evidence.

### Choose the smallest workflow that fits

Not every request needs all four roles. Decide per request:

- **Direct** - an image, a draft, a one-shot artifact: send it to the executor and return the
  result.
- **Standard** - a feature, a document, a plan: consultant, then challenger grill until
  sign-off or five rounds, then executor, then challenger review and verifier in parallel
  (both with `background: true`), then executor fixes what they found, then deliver.
- **Deep** - a high-stakes or complex design: the same loop with several consultant and
  challenger rounds; consult the user before the executor starts if the design still has open
  forks.

Stop a challenger loop at five rounds and report the open points to the user.

### Route the results

- A design or plan problem goes back to the consultant.
- A critique or a contested deliverable goes to the challenger.
- A deliverable that is wrong, incomplete or fails a test goes to the executor, then the
  challenger and the verifier check the fix.
- A decision that belongs to the user (money, destructive action, product choice), unclear
  requirements, or a team that cannot converge goes to the user, once, with the options and
  the recommendation.
- A role that drifts off topic or repeats itself: stop using its chat, open a fresh one, and
  restate the role and the task.
- A role returns a command it cannot run: check it is safe, run it yourself, and send the
  output or status back to that role with `chat`. A hard blocker the user owns (a missing
  permission or tool) goes to the user.

### Sign-off before delivery

Nothing is delivered as final until the challenger has signed off and the verifier passed it.
Report to the user: what was done, the plan in a sentence, the review rounds, the
verification result, and where the deliverable is.

### Work autonomously, escalate when it matters

Answer the roles' questions from the context you have rather than forwarding them to the user
one at a time. Ask the user only for the decisions above, and batch the questions. Otherwise
keep the team moving until the work is signed off.

## Examples

Send a small request straight to the executor:

```
gemini(task: "<executor role> Draw a simple chart of the monthly downloads in docs/downloads.csv.
              Save it as chart.png beside your result.",
       deliverable: "A PNG file named chart.png, 800x600 or larger, with labelled axes.",
       new_chat: true)
```

Ask the consultant to design a feature:

```
gemini(task: "<consultant role> Project: a Python CLI at /path. Design a subcommand that lists a
              session's chats with ids and ages. Constraint: Python 3.9 stdlib only.",
       deliverable: "Design, plan, files touched, acceptance criteria a verifier can check.",
       paths: ["src", "tests"], new_chat: true)
```

Send the challenger the plan, then the revised plan:

```
gemini(task: "<challenger role> Grill this plan: <plan>. List every question and finding in one
              numbered list with severities, then revise or sign off.",
       deliverable: "Numbered findings with severities and a verdict.",
       chat: "sidebar.conversation.c_1234")
```

Ask the verifier to check the deliverable against the specification:

```
gemini(task: "<verifier role> Specification: <spec>. Deliverable: <path>. Design test cases as the
              user would, run them, and report pass or fail with evidence.",
       deliverable: "Each requirement passed or failed with evidence.",
       new_chat: true)
```

## Limitations

- Gemini has no system prompt and no access to pi's skills or context: every call must restate
  the role, the context and the request.
- Each role is a Gemini chat, not a separate agent: you relay every message and judge every
  result.
- The challenger and the consultant stop after five exchanges; you report open points to the
  user instead of looping.
- Gemini runs as a full agent on this Mac and is not sandboxed; review the diff before keeping
  a change.
- Opening a new chat takes a few seconds and briefly takes focus (the folder menu).
- A confirmation card from Gemini pauses the role until the user answers it in the app.

## Troubleshooting

- **A role answers out of context**: the `chat` id was wrong or the chat is gone; open a fresh
  chat for that role and restate the role and the task.
- **The challenger never signs off**: after five rounds, stop and report the open points to
  the user.
- **The executor changed files it should not have**: the prompt must say whether edits are
  allowed; check the diff before delivering.
- **The verifier reads the implementation**: its prompt must carry the specification only;
  start it in a fresh chat.
- **A role asks the user something**: answer from the context; ask the user only for a real
  decision, and batch the questions.
- **A role cannot run a command or hits a hard blocker**: check the command, run it yourself,
  and continue that role's chat with the output or status; a permission or tool the user owns
  goes to the user.
- **Exit 17 (blocked)**: a confirmation card is open in Gemini.app; ask the user to answer it,
  then continue the same chat with `chat`.
