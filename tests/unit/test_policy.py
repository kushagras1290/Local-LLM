from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from suar.policy.commands import classify, is_sensitive
from suar.policy.scope import Scope
from suar.policy.service import COULD_LEAK, INFLUENCED, Facts, Verdict, evaluate

ROOT = "/private/var/empty"


def facts(*argv: str, trusted: bool = True) -> tuple[str, list[str], list[str], bool]:
    result = classify(
        list(argv), Path("/usr/bin") / Path(argv[0]).name, Path(ROOT), (ROOT,), trusted=trusted
    )
    return result.effect, result.forbidden, result.confirm, bool(result.outside_roots)


@pytest.mark.parametrize(
    ("argv", "effect"),
    [
        (["ls", "-la"], "READ"),
        (["git", "status"], "READ"),
        (["git", "commit", "-m", "x"], "REVERSIBLE"),
        (["git", "push"], "EXTERNAL"),
        (["git", "reset", "--hard"], "IRREVERSIBLE"),
        (["git", "-c", "core.pager=evil", "log"], "UNKNOWN"),
        (["git", "config", "core.hooksPath", "x"], "UNKNOWN"),
        (["cargo", "test", "--locked"], "REVERSIBLE"),
        (["cargo", "--config", "x", "test"], "UNKNOWN"),
        (["python3", "-m", "pytest"], "REVERSIBLE"),
        (["python3", "-c", "print(1)"], "UNKNOWN"),
        (["find", ".", "-name", "x"], "READ"),
        (["find", ".", "-delete"], "UNKNOWN"),
        (["rm", "x"], "IRREVERSIBLE"),
        (["curl", "https://example.com"], "EXTERNAL"),
        (["sh", "-c", "ls"], "UNKNOWN"),
        (["never-heard-of-it"], "UNKNOWN"),
    ],
)
def test_effect_classes(argv: list[str], effect: str) -> None:
    assert facts(*argv)[0] == effect


@pytest.mark.parametrize(
    "argv",
    [
        ["sudo", "ls"],
        ["env", "sudo", "ls"],
        ["sh", "-c", "true; sudo rm x"],
        ["security", "find-generic-password"],
        ["csrutil", "disable"],
        ["suar", "approve", "ap-1"],
        ["bash", "-c", "suar approve ap-1"],
    ],
)
def test_hard_denied_commands(argv: list[str]) -> None:
    assert facts(*argv)[1]


def test_a_lookalike_binary_gets_no_trust_from_its_name() -> None:
    assert facts("./ls", trusted=False)[0] == "UNKNOWN"


@pytest.mark.parametrize(
    "argument",
    ["/etc/passwd", "../../etc", "--file=/etc/passwd", "-f/etc/passwd", "~/x", "a=/etc/passwd"],
)
def test_paths_outside_the_roots_are_noticed(argument: str) -> None:
    assert facts("cat", argument)[3]


def test_installs_ask_first() -> None:
    assert "GLOBAL_INSTALL" in facts("brew", "install", "jq")[2]
    assert "GLOBAL_INSTALL" in facts("npm", "install", "-g", "x")[2]
    assert "GLOBAL_INSTALL" in facts("cargo", "install", "x")[2]
    assert "DEPENDENCY_CHANGE" in facts("uv", "add", "httpx")[2]


@pytest.mark.parametrize(
    "path",
    [
        "~/.ssh/config",
        "~/.aws/credentials",
        "/w/.env",
        "/w/.env.local",
        "/w/id_ed25519",
        "/w/server.pem",
        "/w/.git/hooks/pre-commit",
        "/w/.git/config",
        "/w/.GIT/HOOKS/pre-commit",
        "/w/.Git/CONFIG",
        "~/.SSH/known_hosts",
        "~/.\u017fsh/known_hosts",
    ],
)
def test_sensitive_paths(path: str) -> None:
    assert is_sensitive(Path(path).expanduser())


def scope(**extra: object) -> Scope:
    return Scope.model_validate(
        {"scope_id": "s", "effects": ["READ"], "capabilities": ["t"], **extra}
    )


def verdict(item: Facts, chosen: Scope | None = None) -> Verdict:
    return evaluate(item, chosen or scope(), network_enabled=True).verdict


def test_policy_order() -> None:
    assert verdict(Facts("t", "READ")) is Verdict.ALLOW
    assert verdict(Facts("other", "READ")) is Verdict.DENY
    assert verdict(Facts("t", "READ", forbidden=("X",))) is Verdict.DENY
    assert verdict(Facts("t", "UNKNOWN")) is Verdict.CONFIRM
    assert verdict(Facts("t", "READ", outside_roots=("/x",))) is Verdict.CONFIRM
    assert verdict(Facts("t", "READ", confirm=("SENSITIVE_PATH",))) is Verdict.CONFIRM
    assert verdict(Facts("t", "EXTERNAL", needs_network=True)) is Verdict.DENY
    online = scope(network={"enabled": True})
    assert verdict(Facts("t", "EXTERNAL", needs_network=True), online) is Verdict.CONFIRM
    assert (
        evaluate(Facts("t", "READ", needs_network=True), online, network_enabled=False).verdict
        is Verdict.DENY
    )


def test_content_read_by_the_model_removes_standing_consent() -> None:
    def reasons(facts: Facts, private: bool = False, **extra: object) -> tuple[str, ...]:
        chosen = scope(network={"enabled": True}, effects=["READ", "REVERSIBLE"], **extra)
        return evaluate(
            facts, chosen, network_enabled=True, influenced=True, holds_private=private
        ).reasons

    assert reasons(Facts("t", "READ")) == ("WITHIN_SCOPE",)
    assert reasons(Facts("t", "REVERSIBLE")) == (INFLUENCED,)
    assert reasons(Facts("t", "READ", needs_network=True)) == ("WITHIN_SCOPE",)
    assert reasons(Facts("t", "READ", needs_network=True), private=True) == (COULD_LEAK,)
    assert reasons(Facts("t", "REVERSIBLE"), act_after_reading=True) == ("WITHIN_SCOPE",)


@pytest.mark.parametrize(
    "extra",
    [
        {"effects": ["IRREVERSIBLE"]},
        {"effects": ["EXTERNAL"]},
        {"effects": ["UNKNOWN"]},
        {"roots": ["relative"]},
        {"roots": ["/"]},
        {"roots": [str(Path.home())]},
        {"roots": ["/definitely/missing"]},
        {"cost_limit_minor": 1},
        {"surprise": True},
        {"scope_id": "../x"},
        {"expires_utc": "2026-01-01T00:00:00"},
    ],
)
def test_unsafe_scopes_cannot_be_granted(extra: dict[str, object]) -> None:
    with pytest.raises((ValidationError, ValueError)):
        scope(**extra)
