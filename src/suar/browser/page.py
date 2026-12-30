"""What is read out of a rendered page, and how its walls and fields are recognised (B20).

The scripts only read. They run in the page, so everything they return is the page's own claim
about itself: good enough to refuse on, never a reason to trust.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from suar.canonical import canonical_hash

SHORT_PAGE_CHARS: Final = 1500
TEASER_CHARS: Final = 600
MAX_HTML_CHARS: Final = 4_000_000
MAX_NODES: Final = 60_000
# Walls that end the read. A paywall still shows a public part, which may be read as it is.
HARD_WALLS: Final = frozenset(("AUTH_REQUIRED", "CAPTCHA", "MFA_REQUIRED"))
WALL_TEXT: Final = {
    "AUTH_REQUIRED": "this page wants the owner to sign in",
    "CAPTCHA": "this site asks for a human check (CAPTCHA or bot challenge)",
    "MFA_REQUIRED": "this page asks for a verification code",
    "PAYWALL": "this page is behind a paywall",
}
HANDOFF: Final = (
    "SUAR does not sign in, enter codes, solve CAPTCHAs or get around paywalls. Ask the owner how"
    " to continue, or finish and say what could not be read."
)
_CAPTCHA_FRAMES: Final = (
    "google.com/recaptcha",
    "recaptcha.net/recaptcha",
    "hcaptcha.com",
    "challenges.cloudflare.com",
    "captcha-delivery.com",
    "arkoselabs.com",
    "funcaptcha.com",
)
_CHALLENGE_TITLE: Final = re.compile(
    r"just a moment|attention required|are you (a )?(robot|human)|verify (that )?you are (a )?human"
    r"|captcha",
    re.I,
)
_LOGIN: Final = re.compile(r"log[\s_\-]?in|sign[\s_\-]?in|\bsso\b|\bauth", re.I)
_SECRET_FIELD: Final = re.compile(
    r"pass(word|wd|code|phrase)|\bpwd\b|\botp\b|one[\s_\-]?time|\b2fa\b|\bmfa\b|\bcvv\b|\bcvc\b"
    r"|\bcc-|card[\s_\-]?(number|num|no)\b|\bssn\b|social[\s_\-]?security|secret|token|\bpin\b"
    r"|\biban\b|security[\s_\-]?(code|answer)|verification[\s_\-]?code",
    re.I,
)

# A copy of the document without what a reader cannot see. Text hidden by a style sheet, moved
# off screen, made transparent or sized to nothing is a common carrier for injected instructions.
SNAPSHOT_JS: Final = """() => {
  const MAX = MAX_NODES, LIMIT = MAX_CHARS;
  let seen = 0, dropped = 0, complete = true;
  const structural = new Set(['HEAD','TITLE','META','SCRIPT','STYLE','LINK','BR','TIME','BASE']);
  const hidden = (el) => {
    if (structural.has(el.tagName)) return false;
    const style = getComputedStyle(el);
    if (style.display === 'contents') return false;
    if (!el.checkVisibility({opacityProperty: true, visibilityProperty: true})) return true;
    if (parseFloat(style.fontSize) < 1) return true;
    const box = el.getBoundingClientRect();
    if (box.right + window.scrollX < 0 || box.bottom + window.scrollY < 0) return true;
    return (box.width <= 1 || box.height <= 1) && style.overflow !== 'visible';
  };
  const walk = (source, copy) => {
    const from = source.children, to = copy.children;
    for (let i = from.length - 1; i >= 0; i--) {
      if (++seen > MAX) { complete = false; return; }
      if (hidden(from[i])) { to[i].remove(); dropped++; } else walk(from[i], to[i]);
    }
  };
  const copy = document.documentElement.cloneNode(true);
  if (document.body) walk(document.body, copy.querySelector('body') || copy);
  let html = '<!doctype html>' + copy.outerHTML;
  if (html.length > LIMIT) { html = html.slice(0, LIMIT); complete = false; }
  return {html, dropped, complete};
}""".replace("MAX_NODES", str(MAX_NODES)).replace("MAX_CHARS", str(MAX_HTML_CHARS))

SIGNALS_JS: Final = """() => {
  const shown = (el) => el.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const any = (selector) => Array.from(document.querySelectorAll(selector)).some(shown);
  const free = Array.from(document.querySelectorAll('script[type="application/ld+json"]'))
    .some((el) => /"isAccessibleForFree"\\s*:\\s*"?false/i.test(el.textContent || ''));
  return {
    password: any('input[type=password]'),
    otp: any('input[autocomplete~="one-time-code"]'),
    captcha: any('.g-recaptcha, .h-captcha, .cf-turnstile, #challenge-form, [data-sitekey]'),
    frames: Array.from(document.querySelectorAll('iframe[src]')).slice(0, 100)
      .map((el) => String(el.src).slice(0, 300)),
    paywall: free || any('[class*="paywall" i], [id*="paywall" i]'),
    text_length: document.body ? document.body.innerText.length : 0,
    title: document.title.slice(0, 300),
  };
}"""

DESCRIBE_JS: Final = """(elements) => elements.map((el, index) => {
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  const squeeze = (text) => String(text || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
  const label = el.getAttribute('aria-label') || (el.labels && el.labels[0]
    ? el.labels[0].innerText : '') || el.getAttribute('placeholder') || el.getAttribute('title')
    || el.getAttribute('alt') || '';
  const form = el.form || el.closest('form');
  const plain = ['button','submit','reset','checkbox','radio','file','image','hidden','range',
    'color'];
  const secret = tag === 'input' && type === 'password';
  return {
    index, tag, type,
    role: (el.getAttribute('role') || '').toLowerCase().slice(0, 40),
    name: squeeze(label) || squeeze(secret ? '' : el.innerText || el.value),
    href: tag === 'a' && el.hasAttribute('href') ? String(el.href).slice(0, 2048) : '',
    form_action: form ? String(form.action).slice(0, 2048) : '',
    form_method: form ? String(form.method || 'get').toLowerCase() : '',
    autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase().slice(0, 60),
    field: ((el.getAttribute('name') || '') + ' ' + (el.id || '')).toLowerCase().slice(0, 120),
    editable: tag === 'textarea' || el.isContentEditable
      || (tag === 'input' && !plain.includes(type)),
    visible: el.checkVisibility({opacityProperty: true, visibilityProperty: true}),
    disabled: !!el.disabled,
  };
})"""

INTERACTIVE: Final = (
    "a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button],"
    " [role=link], [role=tab], [role=menuitem], [contenteditable=true]"
)
# What stays the same for as long as the element is the one the owner was shown.
_IDENTITY: Final = ("tag", "type", "role", "name", "href", "form_action", "form_method", "field")


def signature(facts: dict[str, object]) -> str:
    return canonical_hash({key: facts.get(key, "") for key in _IDENTITY})


@dataclass(frozen=True, slots=True)
class Element:
    """One element found on a page, addressable until the page navigates."""

    ref: str
    generation: int
    by: str
    value: str
    name: str
    index: int
    facts: dict[str, object]
    # Which one it is among the matches that look the same: (number, of how many).
    twin: tuple[int, int] = (1, 1)

    @property
    def signature(self) -> str:
        return signature(self.facts)

    @property
    def link(self) -> str | None:
        """The address a click would only navigate to, when the element is a plain link."""
        href = str(self.facts.get("href", ""))
        if self.facts.get("tag") != "a" or urlsplit(href).scheme not in ("http", "https"):
            return None
        return href

    @property
    def secret(self) -> bool:
        """A field that takes a credential. The model never types into one."""
        described = " ".join(
            str(self.facts.get(key, "")) for key in ("type", "autocomplete", "field", "name")
        )
        return self.facts.get("type") == "password" or bool(_SECRET_FIELD.search(described))

    def shown(self) -> dict[str, object]:
        row: dict[str, object] = {
            "ref": self.ref,
            "kind": "link" if self.link else "field" if self.facts.get("editable") else "control",
            "name": self.facts.get("name", ""),
        }
        for key in ("role", "type", "href"):
            if self.facts.get(key):
                row[key] = self.facts[key]
        if self.facts.get("disabled"):
            row["disabled"] = True
        return row


def same_element(element: Element, facts: dict[str, object] | None) -> bool:
    return facts is not None and element.signature == signature(facts)


def classify(status: int, url: str, signals: dict[str, object]) -> str | None:
    """Which wall, if any, stands between this page and its content."""
    title = str(signals.get("title", ""))
    length = signals.get("text_length", 0)
    short = isinstance(length, int) and length < SHORT_PAGE_CHARS
    frames = signals.get("frames")
    framed = isinstance(frames, list) and any(
        marker in str(frame) for frame in frames for marker in _CAPTCHA_FRAMES
    )
    widget = bool(signals.get("captcha")) or framed
    challenged = bool(_CHALLENGE_TITLE.search(title))
    if (widget and short) or ((widget or challenged) and status in (403, 429, 503)):
        return "CAPTCHA"
    if status in (401, 407):
        return "AUTH_REQUIRED"
    if signals.get("otp") and short:
        return "MFA_REQUIRED"
    asks = _LOGIN.search(urlsplit(url).path) or _LOGIN.search(title)
    if signals.get("password") and (short or asks):
        return "AUTH_REQUIRED"
    if status == 402 or signals.get("paywall"):
        return "PAYWALL"
    return None


def safe_name(suggested: str) -> str:
    """A download's name as text for the report. It is never used as a path."""
    name = re.sub(r"[^\w.\- ]", "_", suggested.replace("\\", "/").rsplit("/", 1)[-1])
    return name.strip(". ")[:100] or "download"
