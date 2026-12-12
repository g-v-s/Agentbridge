---
name: agentbridge
description: Enable or refresh a handoff project, prepare a handoff before switching agents, or resume from shared notes.
---

# AgentBridge

Follow the user's current request. Leave all project files unchanged during read-only work.

## Enable or refresh

When the user asks to enable handoff, run `scripts/setup.py` from beside this skill and pass
the project folder explicitly. Use `py -3` on Windows, or a full path to a real Python 3.8+
interpreter if the Windows alias is unavailable. Use `python3` on macOS and Linux.

Example on Windows:

```bat
py -3 "<skill folder>\scripts\setup.py" "<project folder>"
```

Report any problems before editing notes. Use the existing spelling of `HANDOFF.md` and
`AGENTS.md`. Fill in the goal, current state and any lasting project instructions you have
verified. Use `--no-transcripts` if the user asks to turn off new transcript copies. Use
`--project-hooks` when the user wants standalone hooks for this checkout.

## Continue

Read the shared handoff notes and relevant entries in the `.handoff` journal. Check Git if
the project uses it. Treat the history as context and follow the current user's instructions.
Summarize where work stands, then continue the requested work.

## Prepare a handoff

Bring the current state and next steps in `HANDOFF.md` up to date and add a log entry.
Update the existing Project instructions section of `AGENTS.md` when you learn something
lasting. Commit only on the user's request.

## Remove

When the user asks to remove AgentBridge from this project, run the same setup command with
`--remove`. Report any files that were kept or cleanup that could not finish. Use the
desktop app or the computer-wide installer for global install and removal.
