"""Independent policy decision service (B12). It never sees model prose, only resolved facts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

from suar.policy.scope import Effect, Scope

INFLUENCED: Final = "CHOSEN_AFTER_READING_CONTENT"
COULD_LEAK: Final = "SENDS_AFTER_READING_PRIVATE_DATA"


class Verdict(StrEnum):
    ALLOW = "ALLOW"
    CONFIRM = "CONFIRM"
    DENY = "DENY"


@dataclass(frozen=True, slots=True)
class Facts:
    """Concrete, code-derived description of what an action would touch."""

    capability: str
    effect: Effect
    # Hard-constraint violations; no scope or approval can lift these.
    forbidden: tuple[str, ...] = ()
    # Conditions that need an owner decision even when the effect class is granted.
    confirm: tuple[str, ...] = ()
    needs_network: bool = False
    outside_roots: tuple[str, ...] = ()
    # Everything that must stay identical between approval and dispatch.
    identity: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    verdict: Verdict
    reasons: tuple[str, ...]


def evaluate(
    facts: Facts,
    scope: Scope,
    *,
    network_enabled: bool,
    influenced: bool = False,
    holds_private: bool = False,
) -> PolicyDecision:
    """Hard constraints, then grants, then conditions needing confirmation.

    ``influenced`` means a model chose this action after seeing content the owner did not write.
    Nothing can tell an injected step from an honest one, so every change then needs the owner.
    ``holds_private`` means that content came from this Mac: a query or URL could carry it away.
    Reading one public page after another discloses nothing private and stays allowed.
    """
    if facts.forbidden:
        return PolicyDecision(Verdict.DENY, facts.forbidden)
    if facts.capability not in scope.capabilities:
        return PolicyDecision(Verdict.DENY, ("CAPABILITY_NOT_GRANTED",))
    if facts.needs_network and not (network_enabled and scope.network.enabled):
        return PolicyDecision(Verdict.DENY, ("DATA_EGRESS_DENIED",))
    confirm = list(facts.confirm)
    if facts.outside_roots:
        confirm.append("OUTSIDE_SCOPE")
    if facts.effect not in scope.effects:
        confirm.append(f"EFFECT_{facts.effect}")
    if not scope.act_after_reading:
        if influenced and facts.effect != "READ":
            confirm.append(INFLUENCED)
        if holds_private and facts.needs_network:
            confirm.append(COULD_LEAK)
    if confirm:
        return PolicyDecision(Verdict.CONFIRM, tuple(dict.fromkeys(confirm)))
    return PolicyDecision(Verdict.ALLOW, ("WITHIN_SCOPE",))
