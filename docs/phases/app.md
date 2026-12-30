# Menu bar app (P2)

A native status-bar app that shows what SUAR is doing and asks for approvals. It is a client of the supervisor over the same local socket as the `suar` command. It holds no state of its own and cannot do anything the command line cannot.

## Build and run

```sh
scripts/build_app.sh          # writes dist/SUAR.app, about 20 s; --install also copies it to /Applications
open dist/SUAR.app
```

Builds with the Command Line Tools alone (Swift 6, warnings are errors); full Xcode is not needed. The app is signed ad hoc, so macOS treats each rebuild as a new app and asks again for notification permission.

## What it does

| Area | Behaviour |
| --- | --- |
| Status item | Shows idle, working, or "needs you". Control-Option-Space opens it from anywhere |
| New task | Objective, mode (Instant, Thinking, Deep Research) and scope. Sent to the supervisor like `suar run` |
| Approvals | The exact command or file, the folder, the effect, and why it is asking, in plain words. Allow and Deny send the nonce and action hash shown on screen, so a decision applies to that one action only |
| Task detail | Summary, sources, checks, steps and files. Read aloud, run again, save a file |
| Folders | Grant a folder (read only, or with changes; with or without internet). Revoke it with `suar scope revoke` |
| Service | Starts the supervisor if it is not running. Does not install a login item |
| Notifications | Off until you turn them on. They carry the task's state only, never its text |

## Activity area

The Voice, Schedules, Memory and Skills tabs under the title open it. It shows only what the supervisor's methods return, and server errors are shown as they are.

| Part | Behaviour |
| --- | --- |
| Health line | `system.doctor`, run when the area opens and on "Check again". Lists each problem |
| Voice | Start listening (`voice.start`, in the chosen folder, quick effort) and Stop. Shows state, microphone and device. With `confirm_transcript` on, correct, send or discard what was heard. Stop talking while a reply is read out |
| Schedules | Next run and last result. Pause, resume, delete |
| Memory | Suggestions in full with their provenance (confirm or delete), then saved memories (delete). One page of each; the command line shows the rest |
| Skills | State, effect, network, test result and revoke reason. Revoke |

While a voice session exists, a red bar with a Stop button is on every screen of the window and the status item shows a microphone. A session started with `suar voice start` shows the same way. "Quit this app" ends the session first. Deleting a schedule or memory and revoking a skill ask for confirmation. Skills are approved, and memory purged, on the command line only.

## What it will not do

- Approve anything by voice, by notification button, or in bulk.
- Open the microphone without a click on "Start listening".
- Start at login by itself. `suar service install` is the only way, and it is optional.
- Capture audio or the screen itself. The app has no microphone or screen access; a voice session runs in the supervisor's voice helper.

## Checks

`dist/SUAR.app/Contents/MacOS/SUAR --self-test DIR` connects to a running supervisor, loads tasks, approvals, scopes and the Activity data, and renders the window to PNG files in light and dark mode. The `preview-*` images draw the listening screens and a list of health problems from made-up data; no session is started. `--deny-first` also denies the first pending approval. `--exercise` needs `SUAR_HOME` and sends every Activity command except `voice.start` to that supervisor, changing its data: use a throwaway home.

Run against a real supervisor during development: the denied `rm` task ended FAILED and the file stayed. With seeded data, pause, resume and delete of a schedule, confirm and delete of a memory, revoke of a skill, and `voice.stop` and `voice.barge_in` were accepted; `voice.discard` and `voice.confirm` answered that no transcript was waiting.

Not exercised by hand: clicking through the live window (including the confirmation dialogs), the hot key, notifications, speech, the folder picker, quitting during a session, and a real voice session (`voice.start` was never sent).
