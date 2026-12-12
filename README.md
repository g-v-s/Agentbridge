<p align="center"><img src="app/logo.png" width="112" alt="AgentBridge logo"></p>

# AgentBridge

Continue a coding project in Claude Code, Codex, GitHub Copilot, or Google Antigravity using
shared handoff notes. `HANDOFF.md` holds the goal, current state, decisions, and next steps.
Each tool's hooks can record the activity that happened before a switch, even if the agent
ran out of time to write a summary.

## Install

The Windows app needs Python 3.8 or newer with tkinter. The command-line tools also work
on macOS and Linux. Git is required when enabling a Git project. A non-Git folder can be
enabled without creating a repository.

1. Download and extract the repository. Open `AgentBridge.exe` or `AgentBridge.cmd`.
   The Windows executable is unsigned, so SmartScreen may ask for confirmation.
2. Select **Install** next to each tool you use, or **Install all**. On Windows, **Change…**
   lets you choose the parent folder for the installed app. The default is
   `%LOCALAPPDATA%\Programs\AgentBridge`.
3. Restart the tools and approve their hooks where prompted. In Codex, use `/hooks` to review them.
4. Select **Enable project…** in the app for each project you want to record. You can
   also enable it from the command line or ask your agent to use the AgentBridge skill.
   Repositories you simply open or review stay untouched.

After a successful app install, you can delete the download and open AgentBridge from its
Start-menu shortcut. The self-test exercises the generated hook commands in a disposable
profile. Use the tool's hook interface and a real session to verify discovery and approval.

## Command line

Use `py -3` on Windows or the full path to a working Python interpreter when launcher
aliases are unavailable. Use `python3` on macOS and Linux.

| Task | Arguments after Python |
|---|---|
| Install all tools | `agentbridge/scripts/install.py` |
| Install selected tools | `agentbridge/scripts/install.py --tools claude,codex` |
| Enable or refresh a project | `agentbridge/scripts/setup.py <project>` |
| Enable a project without saving new transcript copies | `agentbridge/scripts/setup.py <project> --no-transcripts` |
| Create standalone hooks in this checkout | `agentbridge/scripts/setup.py <project> --project-hooks` |
| Switch an existing project to user-level hooks | `agentbridge/scripts/setup.py <project> --no-hooks` |
| Protect a folder and its descendants | `agentbridge/scripts/install.py --protect <folder>` |
| Show tool status and project activity | `agentbridge/scripts/install.py --check <project>` |
| Show enrolled projects | `agentbridge/scripts/install.py --list-projects` |
| Remove AgentBridge from one project | `agentbridge/scripts/setup.py <project> --remove` |
| Remove selected tools | `agentbridge/scripts/install.py --uninstall --tools codex` |
| Remove all tools and clean up projects | `agentbridge/scripts/install.py --uninstall --projects` |
| Remove all tools and keep project files | `agentbridge/scripts/install.py --uninstall --keep-projects` |

A `.no-handoff` file in a project or an ancestor pauses recording from both user and
standalone hooks. Enabling a project with the marker present is refused.

## Handoff

- In Claude Code, run `/agentbridge`. In Codex, use `$agentbridge`. In Copilot and
  Antigravity, ask the agent to use the AgentBridge skill.
- To switch agents, ask the current agent to update `HANDOFF.md`. Open the same project in
  the next agent and ask it to continue. The session hook points it to the handoff notes and
  recent activity.
- If the agent stops abruptly, check the journal and any available transcript. Handoff notes
  change only when you or an agent updates them.
- When supported tool events show a project change during a turn and the handoff hasn't
  been updated, the stop hook asks the agent to update it if the current request permits edits.

## What AgentBridge adds

- One set of handoff notes and marked instructions in the project. Setup reuses the
  existing spelling of `HANDOFF.md`, `AGENTS.md` and `CLAUDE.md`.
- A local journal and a small number of rotations in `.handoff/`. If you edit `journal.md`, your copy
  is kept as a separate `journal-*.md` file and recording continues in a fresh `journal.md`. By default, AgentBridge
  also keeps up to ten copies of recent session transcripts when tools supply supported
  transcript paths.
- One machine-level skill for each installed tool. Standalone mode adds a single shared
  runtime inside `.handoff/agentbridge/`, small local skill entries, and project hook
  settings for this checkout. Refreshing a standalone project keeps its hook configuration.
  Rerun standalone setup after moving the checkout or Python.

Share `HANDOFF.md` and project instructions with your team if they are suitable to commit.
Each collaborator enables recording in their own checkout.

## Privacy

AgentBridge has no telemetry or network service. It redacts common credentials in the journal.
Transcript copies are raw and may contain prompts, outputs, and secrets. Keep those copies
private and use `--no-transcripts` to stop making new ones. Git ignore rules apply to new
untracked files. Setup and recording reject private paths that Git already tracks.

The session hook passes a fixed briefing message to the agent. Repository notes, journal
entries, and commit messages are ordinary project data. An agent that reads them may send
that content to its own model provider as part of your session.

## Remove or upgrade

**Remove all** removes the managed app, skills, user hooks, and diagnostics. It asks whether
to clean up enrolled projects. Choose **Yes** to remove AgentBridge's hooks, recorded activity,
and unchanged templates from those projects. Choose **No** to keep project files and the receipts
needed for later cleanup. Standalone hooks can still run in projects you keep.
The interactive installer accepts the same choice on the command line.
For unattended removal, pass `--projects` to clean projects or `--keep-projects` to keep them.

Unchanged settings come back byte for byte, including files that were empty. Settings changes,
pre-existing project files, and edits to the handoff notes are kept. AgentBridge reports extra files
it can't verify and projects it can't reach. It forgets projects whose folders were deleted, while a
project on a drive that isn't connected keeps its records until you retry. A damaged managed file can be fixed and retried
after the other files are cleaned up. Git ignore rules stay in place while private recordings
remain in the checkout.

When upgrading an older install, rerun setup for each standalone project to refresh its hook
commands. The installer updates existing legacy hooks that share its recorder together.
AgentBridge recognizes unchanged payloads and hook definitions from prior releases. Older
installations recorded limited ownership information, so ambiguous files and backups are kept
for manual review.

## Build and test

Run `app\launcher\build.cmd` to rebuild the Windows launcher with the .NET Framework C#
compiler. The app and hooks use the Python standard library.

```console
python -B -m unittest discover -s tests
```

AgentBridge is released under the [MIT License](LICENSE).
