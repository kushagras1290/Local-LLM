# SUAR

A local agent that works on this Mac on the owner's behalf. It takes an objective, chooses tools, asks before anything it was not already allowed to do, checks the result, and reports with evidence. The only model is Qwen3-4B (4-bit), running on the machine itself. There is no cloud inference and no paid fallback.

**Status: in development. Do not rely on it for anything important yet.** The features below are built and pass their automated tests. Several have never been run against the real microphone, screen, coding agent or login item: see [not verified live](#not-verified-live).

## Before you run it

SUAR acts on your Mac: it can read and change files, run commands, open apps and send WhatsApp messages. It asks before anything you have not allowed, but it is new software driven by a small model, and it makes mistakes. Read each approval before you accept it, start with a throwaway folder, and see [known limits](docs/threat-model/README.md).

## Set up

Needs Apple Silicon, macOS 26 or newer (developed on macOS 27), about 16 GB of memory, 5 GB of disk, the Command Line Tools and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/kushagras1290/Local-LLM.git
cd Local-LLM
scripts/setup.sh          # downloads the 2.3 GB model and checks every file against a pinned digest
.venv/bin/suar service start
```

Then open SUAR from Applications and add a folder with **+**. State goes to `~/Library/Application Support/SUAR` and logs to `~/Library/Logs/SUAR`.

macOS asks for permissions as features are first used: Microphone for voice; Accessibility and Screen Recording for desktop control; Contacts and Automation for sending messages and reusing browser tabs.

## The app

One chat window, typed or spoken. Each reply shows the plan and every tool call, and approvals appear in the conversation. Press the microphone to talk; it is on only until you turn it off. **Ctrl+Enter** adds a line. Statements such as "from now on answer in one line" are saved in your own words and applied to later chats; see and delete them under **Memory**.

## Use

```sh
alias suar=$PWD/.venv/bin/suar   # from the cloned folder
suar service start
suar doctor

# Say what may happen without asking. Everything else needs your approval.
suar scope grant demo --root ~/code/demo --write

suar run --scope demo "Which port does the server in ~/code/demo use?"
suar exec --scope demo --cwd ~/code/demo -- make test

suar approvals            # what is waiting, with the exact command or file
suar approve ap-...       # allows that one action, once
suar list
suar report t-...
suar system stop          # emergency stop: cancels everything and exits
```

`suar service install` makes it start at login. That is optional and nothing does it for you.

### What asks and what does not

| Action | Within a `--write` scope |
| --- | --- |
| Read files, list folders, `git status`, `ls` | Runs |
| Reversible change: write, move, trash, `make test`, `git commit` | Runs, confined by the OS to the scope's folders |
| The same change, when the model chose it after reading any file or output | Asks |
| Use the network after reading private content | Asks |
| `rm`, `git reset`, `git push`, installs, unknown programs, anything outside the folders | Asks every time |
| `open`, `launchctl`, `osascript`, `at`, `crontab` | Asks every time, with a warning |
| `sudo`, Keychain access, macOS security settings, SUAR's own files | Refused, cannot be approved |

The third row exists because text in a file can steer a 4B model: in testing, a planted instruction in a README did. `--act-after-reading` turns the rule off for one scope. Use it only for folders whose contents you wrote yourself.

### How you are asked

SUAR asks at the moment it needs you, and shows the exact command:

- **In the terminal,** `suar run` and `suar exec` stop and ask `Allow this exact action once? [y/N]`.
- **In the menu bar app,** the prompt opens by itself with **Deny** and **Allow once**. It does not take your keyboard.
- **With nobody there** (a schedule, or a piped command), the task waits. `suar approvals` lists it.

The prompt is written by SUAR from the command itself, not by the model, so the model cannot describe one thing and run another.

### Starting apps and scripting

```sh
suar exec --scope demo --cwd ~/code/demo -- open index.html
```

You are warned first, because what a launcher starts is not sandboxed: it has your full rights and SUAR cannot stop it. Only a command that is itself one of those programs can do this; a script or build that calls one is still blocked. Targeting SUAR, or asking for administrator privileges, is always refused.

If SUAR stops midway through an action it cannot check, it does not repeat it. It asks what happened: `suar resolve a-... performed` or `not-performed`.

## Features

| What | Command | Details |
| --- | --- | --- |
| Web search and cited answers | `suar run` with a `--network` scope | [research](docs/phases/research.md) |
| Menu bar app | `dist/SUAR.app` | [app](docs/phases/app.md) |
| Audio, video, PDF and Office documents, with citations | a scope with the `media.*` and `document.read` capabilities; `suar media` | [media](docs/phases/media.md) |
| Tool servers (MCP), pinned at approval | `suar mcp` | [mcp](docs/phases/mcp.md) |
| Export and purge your data | `suar privacy` | [privacy](docs/phases/privacy.md) |
| Diagnostics bundle and metrics | `suar diagnose`, `suar metrics` | [diagnostics](docs/phases/diagnostics.md) |
| Acceptance scorecard | `suar evaluate` | [scorecard](docs/evidence/scorecard.md) |
| Headless browser | `suar browser` | [browser](docs/phases/browser.md) |
| Memory you can see and delete | `suar memory` | [memory](docs/phases/memory.md) |
| Reviewed, revocable skills | `suar skill` | [skills](docs/phases/skills.md) |
| Desktop control | `suar desktop` | [desktop](docs/phases/desktop.md) |
| Project dependencies | `suar deps` | [deps](docs/phases/deps.md) |
| Coding-agent delegation | `suar coding` | [coding](docs/phases/coding.md) |
| Schedules and reminders | `suar schedule`, `suar remind` | [schedule](docs/phases/schedule.md) |
| Voice, only between start and stop | `suar voice` | [voice](docs/phases/voice.md) |
| Local adaptation from your corrections | `suar adapt` | [adapt](docs/phases/adapt.md) |

The local model has a small context. When a scope allows more tools than fit, the model is shown the file, shell and web tools, any the task has used or your request names, and the closest matches to your wording. If it says it cannot do something a tool covers, name the tool (for example `deps.plan`) or use a scope with fewer capabilities. What may run is still decided by the scope alone.

## Not verified live

Tests use stand-ins for these, so treat them as untested until you have tried them:

- Microphone and speech.
- Screen Recording and Accessibility.
- Delegating to a real Claude Code or Codex installation (neither is installed here).
- `suar service install`.
- Real moves to the Trash.
- Most buttons in the app, and speaking to it inside the chat.
- Sending a WhatsApp message from start to finish.
- Setup on any Mac other than the one it was built on.

## License

Copyright (C) 2026 kushagras1290. Licensed under the [GNU General Public License, version 3](LICENSE) only, with no warranty. If you share a changed version, it must stay under the same license. The model and the libraries it downloads have their own licenses.

## Develop

```sh
scripts/test.sh                                                # unit, security, integration; in parallel
export PYTHONPATH=tests
.venv/bin/python scripts/model_lock.py -- .venv/bin/pytest -m hardware tests/hardware   # real model
.venv/bin/ruff check src tests scripts && .venv/bin/mypy
.venv/bin/python scripts/model_lock.py -- .venv/bin/python scripts/benchmark.py out.json
```

Keep the clone inside your home folder: one sandbox test depends on it. Desktop, memory, voice and media tests need their helpers built first. Set `SUAR_HOME` to a scratch folder to try things without touching real state.

- [Threat model and known limits](docs/threat-model/README.md)
- [Runbook](docs/runbooks/README.md)
- [Decisions](docs/adr/)
- [P0 measurements](docs/evidence/p0.md)
