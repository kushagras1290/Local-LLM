"""Permission lifecycle (P8-04, RB09): look, explain, never ask in the background.

``probe`` runs the helper's ``status`` command, which only reads. macOS shows its one prompt
when the owner starts a session; a refusal is reported with the pane to open, and nothing here
or in the session manager retries on its own.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from suar import features
from suar.errors import ToolFailure
from suar.voice.settings import VoiceSettings

PROBE_SECONDS = 15.0
MAX_OUTPUT_BYTES = 64 * 1024
MICROPHONE_PANE = "System Settings > Privacy & Security > Microphone"
DICTATION_PANE = "System Settings > Keyboard > Dictation"
TEXT_FALLBACK = "Typed requests (suar run, the menu bar) keep working."

Row = dict[str, object]


def identity_name(settings: VoiceSettings) -> str:
    if settings.permission_identity == "helper":
        return "suar-voice"
    return "the app that started SUAR (for example Terminal)"


def explain(code: str, settings: VoiceSettings) -> str:
    """An owner-facing sentence for a helper error code, naming where to fix it."""
    who = identity_name(settings)
    messages = {
        "MICROPHONE_DENIED": f"Microphone access is off for {who}. Turn it on in"
        f" {MICROPHONE_PANE}, then start the session again. {TEXT_FALLBACK}",
        "MICROPHONE_RESTRICTED": "Microphone access is restricted on this Mac by a profile or"
        f" Screen Time, so SUAR cannot ask for it. {TEXT_FALLBACK}",
        "MICROPHONE_NOT_DETERMINED": f"macOS has not been asked for microphone access for {who}"
        " yet. Start a voice session and answer the prompt once.",
        "SCREEN_LOCKED": "The screen is locked. Unlock it, then start the voice session.",
        "NO_INPUT_DEVICE": "No microphone is available. Connect one, or choose an input in"
        " System Settings > Sound > Input.",
        "SPEECH_MODEL_MISSING": "The on-device speech model for this language is not installed."
        " Install it once with: dist/helpers/suar-voice install-model (or add the language in"
        f" {DICTATION_PANE}). {TEXT_FALLBACK}",
        "SPEECH_LOCALE_UNSUPPORTED": "macOS has no on-device speech model for the configured"
        f" language; set features.voice.locale to a supported one. {TEXT_FALLBACK}",
        "SPEECH_UNAVAILABLE": f"On-device speech recognition is not available. {TEXT_FALLBACK}",
    }
    return messages.get(code, f"The voice helper failed ({code}). {TEXT_FALLBACK}")


def probe(settings: VoiceSettings) -> dict[str, object]:
    """What the helper would find if a session started now. Reads only; cannot prompt."""
    try:
        executable: Path = features.helper("voice")
    except ToolFailure as error:
        return {"helper": "missing", "detail": error.message}
    argv = [str(executable), "status", "--locale", settings.locale]
    if settings.permission_identity == "helper":
        argv.append("--own-identity")
    try:
        done = subprocess.run(  # noqa: S603 - our own helper, fixed arguments
            argv, capture_output=True, timeout=PROBE_SECONDS, check=False, stdin=subprocess.DEVNULL
        )
        report = json.loads(done.stdout[:MAX_OUTPUT_BYTES]) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        return {"helper": "failed", "detail": type(error).__name__}
    if not isinstance(report, dict):
        return {"helper": "failed", "detail": f"exit code {done.returncode}"}
    return {"helper": "ok", **report}


def _row(check: str, status: str, detail: str) -> Row:
    return {"check": check, "status": status, "detail": detail}


def doctor_rows(report: dict[str, object], settings: VoiceSettings) -> list[Row]:
    if report.get("helper") != "ok":
        status = "SKIP" if report.get("helper") == "missing" else "FAIL"
        return [_row("voice_helper", status, str(report.get("detail")))]
    microphone = str(report.get("microphone"))
    detail = {
        "authorized": f"granted to {identity_name(settings)}",
        "not_determined": explain("MICROPHONE_NOT_DETERMINED", settings),
        "restricted": explain("MICROPHONE_RESTRICTED", settings),
    }.get(microphone, explain("MICROPHONE_DENIED", settings))
    status = {"authorized": "PASS", "not_determined": "SKIP"}.get(microphone, "FAIL")
    rows = [_row("voice_helper", "PASS", "built"), _row("voice_microphone", status, detail)]
    engine = report.get("engine")
    engine = engine if isinstance(engine, dict) else {}
    if not engine.get("available"):
        speech = _row("voice_speech", "FAIL", explain("SPEECH_UNAVAILABLE", settings))
    elif engine.get("locale") is None:
        speech = _row("voice_speech", "FAIL", explain("SPEECH_LOCALE_UNSUPPORTED", settings))
    elif not engine.get("model_installed"):
        speech = _row("voice_speech", "FAIL", explain("SPEECH_MODEL_MISSING", settings))
    else:
        speech = _row(
            "voice_speech",
            "PASS",
            f"on-device model for {engine['locale']} is installed; no audio leaves this Mac",
        )
    return [*rows, speech]
