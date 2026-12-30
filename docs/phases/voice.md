# Voice (P8-01, P8-02, P8-04)

Say a request instead of typing it. The microphone is on only between `start` and the end of
that session. Speech is turned into text on this Mac.

## Set up

    scripts/build_helper.sh voice
    suar voice permissions                     # reads only
    dist/helpers/suar-voice install-model      # if the speech model is missing

macOS asks for Microphone access at the first `start`. The speech model can also be added under
System Settings > Keyboard > Dictation.

## How to use it

    suar voice start --scope work              # silent replies
    suar voice start --scope work --speak      # read replies aloud
    suar voice status                          # state, what was heard, why it last ended
    suar voice quiet                           # stop talking; tasks carry on
    suar voice stop

Without `--scope` it uses `scope-status`; `--mode` defaults to `instant`. You can also say
"stop listening". If `wake_word` is set, only sentences that start with it count.

Each sentence becomes an ordinary task in that scope, with the same rules and approvals as a
typed one. With `confirm_transcript = true`, the text waits for you:

    suar voice confirm                         # send as heard
    suar voice confirm "corrected text"
    suar voice discard

## What it will not do

- Approve anything by voice. Approve on screen (`suar approvals`); a spoken yes or no is
  ignored while an approval is waiting.
- Send audio off the Mac.
- Restart a session by itself, or start at login.
- Read code or links aloud; only the report summary is spoken.

A session ends on: `stop` or the stop phrase, 5 minutes without activity, sleep, screen lock,
user switch, a microphone change, or SUAR stopping. It also ends if SUAR fails while handling
what was heard. If the helper cannot be confirmed to have exited, the status shows the
microphone as `UNKNOWN` and no new session starts until the supervisor is restarted.

A sentence that had begun to play counts as SUAR's own speech even when it was interrupted, and
is ignored if heard back. A request that repeats those words within a few seconds is therefore
ignored too.

The text of what you said is stored with the task, like typed text.

## Settings

| Key | Default | Meaning |
|---|---|---|
| `[voice] tts_auto_play` | false | Speak replies without `--speak` |
| `[voice] active_session_timeout_seconds` | 300 | Inactivity limit |
| `[features.voice] locale` | `en-US` | Speech language |
| `permission_identity` | `helper` | `helper` or `launcher` |
| `confirm_transcript` | false | Hold text until you confirm |
| `barge_in` / `echo_cancellation` | true / true | Interrupt spoken replies |
| `end_of_utterance_ms` | 900 | Pause that ends a sentence |
| `max_pending_tasks` | 2 | Further sentences are dropped as busy |
| `max_spoken_chars` | 600 | Reply length read aloud |
| `tts_voice`, `tts_rate_percent`, `tts_volume_percent` | system, system, 100 | Voice |

Also in `[features.voice]`: `wake_word` (unset), `stop_phrases`.

## When something looks wrong

| You see | Do |
|---|---|
| `MICROPHONE_DENIED` / `MICROPHONE_RESTRICTED` | System Settings > Privacy & Security > Microphone |
| `MICROPHONE_NOT_DETERMINED` | Answer the macOS prompt, then start again |
| `SPEECH_MODEL_MISSING` | Install the speech model (above) |
| `SPEECH_LOCALE_UNSUPPORTED` | Change `locale` |
| `NO_INPUT_DEVICE` | Connect a microphone |
| `SCREEN_LOCKED` | Unlock, then start again |
| Session ended by itself | `suar voice status` shows the reason |

## Verified, and not

- Automated tests with a scripted stand-in for the helper: `tests/integration/test_voice.py`,
  `tests/security/test_voice.py`.
- `tests/hardware/test_voice.py` feeds recorded speech to the real helper without opening the
  microphone. It was not run for this page.
- **Not verified live:** the microphone, its permission prompt, spoken replies, barge-in, echo
  cancellation, and recognition of your voice.
