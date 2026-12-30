"""Text on its way in (transcripts) and out (spoken replies). Pure functions, no I/O."""

from __future__ import annotations

import re

from suar.redaction import redact

MAX_PARTIAL_CHARS = 500
ECHO_OVERLAP = 0.6
OMITTED = "Code is on screen."
MORE = "The full report is on screen."
# Bare answers that only make sense as a reply to an approval prompt. Voice never approves, so
# while an approval is waiting these are dropped instead of becoming a meaningless task.
DECISIONS = frozenset(
    {
        "yes", "yeah", "yep", "ok", "okay", "sure", "approve", "approved", "allow", "allow it",
        "confirm", "confirmed", "go ahead", "do it", "yes please", "yes do it", "approve it",
        "no", "nope", "deny", "denied", "cancel", "reject", "don't", "do not",
    }
)  # fmt: skip
_WORD = re.compile(r"[a-z0-9']+")
_FENCE = re.compile(r"```.*?(```|\Z)", re.DOTALL)
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"https?://\S+")
_MARKUP = re.compile(r"[*_#`>|]+")
# Synthesiser directives such as [[volm 1]] must never arrive from a report.
_DIRECTIVE = re.compile(r"\[\[.*?(\]\]|\Z)", re.DOTALL)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def clean_transcript(text: str) -> str:
    """Printable characters only, single spaces. The words themselves are left alone."""
    kept = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(kept.split())


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def strip_wake_word(text: str, wake_word: str) -> str | None:
    """The rest of the utterance when it opens with the wake word, else None."""
    opening = r"\W+".join(re.escape(word) for word in words(wake_word))
    match = re.match(rf"^\W*{opening}(?:\W+|$)(.*)$", text, re.IGNORECASE | re.DOTALL)
    return match.group(1).strip() if match else None


def is_phrase(text: str, phrases: list[str]) -> bool:
    return any(words(text) == words(phrase) for phrase in phrases)


def is_bare_decision(text: str) -> bool:
    return " ".join(words(text)) in DECISIONS


def is_echo(text: str, spoken: list[str]) -> bool:
    """True when most of what was heard is what SUAR itself just said."""
    heard = words(text)
    said = {word for sentence in spoken for word in words(sentence)}
    if not heard or not said:
        return False
    return sum(word in said for word in heard) / len(heard) >= ECHO_OVERLAP


def spoken_sentences(summary: str, limit: int) -> list[str]:
    """A report summary as short sentences fit to be read aloud: no code, markup or secrets."""
    text = _DIRECTIVE.sub(" ", _FENCE.sub(f" {OMITTED} ", redact(summary)))
    text = _URL.sub("a link", _LINK.sub(r"\1", text))
    text = " ".join(_MARKUP.sub(" ", clean_transcript(text.replace("\n", ". "))).split())
    sentences: list[str] = []
    used = 0
    for sentence in _SENTENCE.split(text):
        sentence = sentence.strip(" .")
        if not sentence:
            continue
        if used + len(sentence) > limit:
            sentences.append(MORE)
            break
        sentences.append(sentence + ("" if sentence[-1] in "!?" else "."))
        used += len(sentence)
    return sentences
