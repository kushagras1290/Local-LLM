"""Applications SUAR keeps away from. The helper carries the same lists and checks them again."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

# Windows that hold credentials or grant authority: never observed, captured, opened or acted on.
PROTECTED_APPS: Final = frozenset(
    {
        "com.apple.SecurityAgent",
        "com.apple.LocalAuthentication.UIAgent",
        "com.apple.UserNotificationCenter",
        "com.apple.coreservices.uiagent",
        "com.apple.loginwindow",
        "com.apple.accessibility.universalAccessAuthWarn",
        "com.apple.AuthenticationServicesCore.AuthenticationServicesAgent",
        "com.apple.keychainaccess",
        "com.apple.Passwords",
        "com.apple.Passwords.MenuBarExtra",
        "com.1password.1password",
        "com.agilebits.onepassword7",
        "com.agilebits.onepassword-osx",
        "com.bitwarden.desktop",
        "com.lastpass.LastPass",
        "com.dashlane.Dashlane",
        "com.dashlane.dashlanephonefinal",
        "org.keepassxc.keepassxc",
        "in.sinew.Enpass-Desktop",
        "me.proton.pass.electron",
        "com.nordpass.macos.NordPass",
        "com.callpod.keepermac.lite",
        "com.markmcguill.strongbox.mac",
        "com.outercorner.Secrets",
        "com.apple.ScreenSharing",
        # SUAR's own app shows the approval buttons; driving it would be self-approval.
        "com.suar.mac",
        "com.suar.helper.desktop",
    }
)
# Readable, never changed: every pane of System Settings can alter what this Mac allows.
UNTOUCHABLE_APPS: Final = frozenset({"com.apple.systempreferences", "com.apple.SystemSettings"})
# What is typed or chosen in one of these runs as a command, outside the shell policy and the
# sandbox, so nothing is ever pressed, typed or chosen in them.
RUNS_COMMANDS: Final = frozenset(
    {
        "com.apple.Terminal",
        "com.googlecode.iterm2",
        "dev.warp.Warp-Stable",
        "net.kovidgoyal.kitty",
        "org.alacritty",
        "com.mitchellh.ghostty",
        "com.github.wez.wezterm",
        "co.zeit.hyper",
        "com.apple.ScriptEditor2",
        "com.apple.Automator",
        "com.apple.shortcuts",
    }
)
# Handing one of these a file runs it.
RUNS_WHAT_IT_OPENS: Final = RUNS_COMMANDS | frozenset(
    {
        "com.apple.finder",
        "com.apple.installer",
        "com.apple.archiveutility",
        "com.apple.DiskImageMounter",
        "com.apple.JavaLauncher",
        "org.python.PythonLauncher",
    }
)


def listed(bundle_id: str, names: Iterable[str]) -> bool:
    """LaunchServices ignores the case of a bundle id, so every list here does too."""
    return bundle_id.casefold() in {name.casefold() for name in names}


def refusals(
    bundle_id: str, *, acting: bool, allowed: tuple[str, ...], extra: tuple[str, ...]
) -> tuple[str, ...]:
    """Hard reasons this application is out of bounds. No scope or approval lifts them."""
    reasons: list[str] = []
    if listed(bundle_id, PROTECTED_APPS) or listed(bundle_id, extra):
        reasons.append("PROTECTED_APP")
    elif acting and listed(bundle_id, UNTOUCHABLE_APPS):
        reasons.append("PROTECTED_APP")
    elif acting and listed(bundle_id, RUNS_COMMANDS):
        reasons.append("WOULD_EXECUTE")
    if allowed and bundle_id not in allowed:
        reasons.append("APP_NOT_ALLOWED")
    return tuple(reasons)
