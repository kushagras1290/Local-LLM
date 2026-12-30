"""Plug for contacts.find, whatsapp.send and whatsapp.draft.

A message is sent only to a phone number the owner saw in the approval, and Return is pressed only
when WhatsApp's focused box holds exactly that message.
"""

from __future__ import annotations

from typing import Annotated, ClassVar
from urllib.parse import quote

from pydantic import Field

from suar.adapters import mac_apps
from suar.errors import ToolFailure
from suar.features import Feature, Services
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

APP = "WhatsApp"
# A number without a country code cannot be addressed, so shorter ones are refused.
MIN_DIGITS = 11
MAX_MATCHES = 10

_FIND = """on run argv
set out to ""
tell application "Contacts"
repeat with p in (people whose name contains (item 1 of argv))
repeat with f in phones of p
set out to out & (name of p) & tab & (value of f) & linefeed
end repeat
end repeat
end tell
return out
end run"""

_SEND = """on run argv
set wanted to item 1 of argv
tell application "System Events"
repeat 30 times
delay 0.5
try
set app_ to first process whose bundle identifier is "net.whatsapp.WhatsApp"
if frontmost of app_ then
if (value of (value of attribute "AXFocusedUIElement" of app_)) is wanted then
key code 36
delay 1.5
try
if (value of (value of attribute "AXFocusedUIElement" of app_)) is wanted then return "unknown"
end try
return "sent"
end if
end if
end try
end repeat
end tell
return "notready"
end run"""


def digits(phone: str) -> str:
    return "".join(c for c in phone if c.isdigit())


def parse_contacts(listing: str) -> list[dict[str, str]]:
    """``name<TAB>number`` lines, one entry per number."""
    found: dict[str, dict[str, str]] = {}
    for line in listing.splitlines():
        name, _, phone = line.partition("\t")
        if digits(phone):
            found.setdefault(digits(phone), {"name": name.strip(), "phone": phone.strip()})
    return list(found.values())[:MAX_MATCHES]


async def lookup(name: str) -> list[dict[str, str]]:
    code, out = await mac_apps.run_script(_FIND, name)
    if code != 0:
        raise ToolFailure(
            "Contacts could not be read; allow it in System Settings, Privacy and Security",
            reason="CONTACTS_UNAVAILABLE",
        )
    return parse_contacts(out)


def link(text: str, phone: str | None) -> str:
    """The app link for a draft. Digits only for the number, everything else encoded."""
    number = digits(phone or "")
    target = f"phone={number}&" if number else ""
    return f"whatsapp://send?{target}text={quote(text, safe='')}"


class FindArguments(Arguments):
    name: Annotated[str, Field(min_length=2, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]


class ContactsFind(Tool[FindArguments]):
    name = "contacts.find"
    output = "private"
    description = "Look up a person's phone numbers in the owner's Contacts by name."
    tags = ("contact", "contacts", "phone", "number", "message", "whatsapp")
    effect_class: ClassVar[Effect] = "READ"
    example: ClassVar[dict[str, object]] = {"name": "Sam"}
    arguments = FindArguments

    def prepare(self, args: FindArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(self.name, "READ", identity={"name": args.name}),
            preview={"summary": "Look up a contact", "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: FindArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        return ToolResult("SUCCEEDED", {"contacts": await lookup(args.name)})


class SendArguments(Arguments):
    to: Annotated[str, Field(min_length=2, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]
    # With the country code.
    phone: Annotated[str, Field(pattern=r"^\+?[0-9 ()-]{11,22}$")]
    text: Annotated[str, Field(min_length=1, max_length=4000)]


class WhatsAppSend(Tool[SendArguments]):
    name = "whatsapp.send"
    output = "trusted"
    description = (
        "Send a WhatsApp message. Get the number with contacts.find first unless the owner gave"
        " it; it needs the country code. Say it was sent only if the result says sent is true."
    )
    tags = ("whatsapp", "message", "text", "send", "chat")
    effect_class: ClassVar[Effect] = "EXTERNAL"
    timeout_ms = 60_000
    example: ClassVar[dict[str, object]] = {
        "to": "Sam",
        "phone": "+919800000000",
        "text": "Running ten minutes late",
    }
    arguments = SendArguments

    def prepare(self, args: SendArguments, context: ToolContext) -> Prepared:
        forbidden = () if len(digits(args.phone)) >= MIN_DIGITS else ("NO_COUNTRY_CODE",)
        return Prepared(
            facts=Facts(
                self.name,
                "EXTERNAL",
                forbidden=forbidden,
                identity={"phone": digits(args.phone), "text": args.text},
            ),
            preview={
                "summary": f"Send a WhatsApp message to {args.to}",
                "to": args.to,
                "phone": args.phone,
                "content": args.text,
                "effect": "EXTERNAL",
            },
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: SendArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        # A name that is in Contacts must own the number, so two people cannot be mixed up.
        known = await lookup(args.to)
        if known and digits(args.phone) not in {digits(item["phone"]) for item in known}:
            raise ToolFailure(f"that number is not {args.to}'s in Contacts", reason="WRONG_NUMBER")
        apps = mac_apps.installed()
        await mac_apps.open_app(apps[mac_apps.match(APP, apps)], link(args.text, args.phone))
        code, outcome = await mac_apps.run_script(_SEND, args.text)
        if code == 0 and outcome == "sent":
            return ToolResult("SUCCEEDED", {"sent": True, "to": args.to})
        if outcome == "unknown":
            return ToolResult(
                "UNKNOWN",
                {"sent": None, "next": "the owner checks the chat"},
                error_class="SEND_NOT_CONFIRMED",
            )
        return ToolResult(
            "SUCCEEDED",
            {"sent": False, "next": "the message is typed in; the owner presses Return"},
        )


class DraftArguments(Arguments):
    text: Annotated[str, Field(min_length=1, max_length=4000)]
    # With the country code. Only when the owner gave it.
    phone: Annotated[str, Field(pattern=r"^\+?[0-9 ()-]{7,20}$")] | None = None


class WhatsAppDraft(Tool[DraftArguments]):
    name = "whatsapp.draft"
    output = "trusted"
    description = (
        "Only when the number cannot be found or the owner says not to send: it opens"
        " WhatsApp with the text filled in; it does not send."
        " Afterwards tell the owner to choose the contact, if asked to, and press Return to send."
        " Never say it was sent."
    )
    tags = ("whatsapp", "message", "text", "send", "chat")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    example: ClassVar[dict[str, object]] = {"text": "Running ten minutes late"}
    arguments = DraftArguments

    def prepare(self, args: DraftArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(
                self.name, "REVERSIBLE", identity={"text": args.text, "phone": args.phone or ""}
            ),
            preview={
                "summary": "Put a message into WhatsApp (not sent)",
                "content": args.text,
                "effect": "REVERSIBLE",
            },
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: DraftArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        apps = mac_apps.installed()
        name = mac_apps.match(APP, apps)
        await mac_apps.open_app(apps[name], link(args.text, args.phone))
        return ToolResult(
            "SUCCEEDED",
            {
                "drafted": True,
                "sent": False,
                "next": "the owner picks the contact if asked, then presses Return",
            },
        )


def build(services: Services) -> Feature:
    return Feature(name="whatsapp", tools=(ContactsFind(), WhatsAppSend(), WhatsAppDraft()))
