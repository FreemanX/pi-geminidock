# Gemini task brief

## Task
<task>

## Working rules
- Work only inside <project_dir>.
- Allowed paths: <paths>. Do not read anything outside them.
- Do not modify, create or delete any file outside this task directory.
- This is a read-and-report task: do not modify any existing project file.
- You have no terminal and no network. Use only the files you can read.
- If the task appears to need anything outside the allowed paths, stop and report
  that instead of reading it.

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
