#!/bin/sh
# SUAR uninstall and disaster stop (manual RB14, RB15). See docs/runbooks/uninstall.md.
#
#   scripts/uninstall.sh [--dry-run] [--keep-data | --purge-data [--yes]] [--export DIR]
#                        [--suar PATH]
#
# Stops the supervisor, removes the login item, and keeps (default) or deletes SUAR's data.
# It only ever touches SUAR's own label, SUAR's own home and log directory, and a process that
# is provably a suar-supervisor of this user. Everything is decided and checked before the
# first change is made.
set -eu

LABEL="com.suar.agent"
STOP_SECONDS=40
EXIT_WAIT_SECONDS=25
EXPORT_SECONDS=600

say() { printf '%s\n' "$*"; }
fail() {
    printf 'uninstall: %s\n' "$*" >&2
    exit 1
}
usage() {
    say "usage: uninstall.sh [--dry-run] [--keep-data | --purge-data [--yes]] [--export DIR] [--suar PATH]"
    say "  --dry-run      print every action, change nothing"
    say "  --keep-data    keep tasks, reports, backups and logs (default)"
    say "  --purge-data   delete SUAR's home and log directory after confirmation"
    say "  --yes          confirm --purge-data without a prompt"
    say "  --export DIR   run 'suar privacy export DIR' first; stop if it fails"
    say "  --suar PATH    the suar command (default: .venv/bin/suar beside this script)"
}

DRY_RUN=0
PURGE=0
YES=0
EXPORT=""
SUAR_CLI=""
while [ "$#" -gt 0 ]; do
    case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --keep-data) PURGE=0 ;;
    --purge-data) PURGE=1 ;;
    --yes) YES=1 ;;
    --export)
        [ "$#" -ge 2 ] || fail "--export needs a directory"
        EXPORT=$2
        shift
        ;;
    --suar)
        [ "$#" -ge 2 ] || fail "--suar needs a path"
        SUAR_CLI=$2
        shift
        ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        usage >&2
        exit 2
        ;;
    esac
    shift
done

# -- where things are -------------------------------------------------------------------------

[ "$(id -u)" -ne 0 ] || fail "do not run this as root; SUAR is a per-user installation"
[ -n "${HOME:-}" ] && [ -d "$HOME" ] || fail "HOME is not set to a directory"
# Without these a running supervisor cannot be told from a stale lock file.
[ -x /usr/sbin/lsof ] && [ -x /bin/ps ] || fail "needs /usr/sbin/lsof and /bin/ps"

physical() { (CDPATH='' cd -- "$1" 2>/dev/null && pwd -P); }

SCRIPT_DIR=$(physical "$(dirname -- "$0")") || fail "cannot locate this script"
REPO=$(dirname -- "$SCRIPT_DIR")
[ -n "$SUAR_CLI" ] || SUAR_CLI="$REPO/.venv/bin/suar"

# The same rule as suar.paths.AppPaths.default.
if [ -n "${SUAR_HOME:-}" ]; then
    case "$SUAR_HOME" in
    /*) ;;
    *) fail "SUAR_HOME must be an absolute path" ;;
    esac
    ROOT=$SUAR_HOME
    LOGS="$SUAR_HOME/logs"
    DEFAULT_HOME=0
else
    ROOT="$HOME/Library/Application Support/SUAR"
    LOGS="$HOME/Library/Logs/SUAR"
    DEFAULT_HOME=1
fi
while [ "${ROOT%/}" != "$ROOT" ]; do ROOT=${ROOT%/}; done
[ -n "$ROOT" ] || fail "refusing to treat / as SUAR's home"
RUN="$ROOT/run"
SOCKET="$RUN/suar.sock"
LOCK="$RUN/supervisor.lock"

if [ -n "${SUAR_LAUNCH_AGENTS_DIR:-}" ]; then
    AGENTS=$SUAR_LAUNCH_AGENTS_DIR
    # A substitute directory means a test: the real launchctl is then never called.
    LAUNCHCTL=${SUAR_LAUNCHCTL:-}
else
    AGENTS="$HOME/Library/LaunchAgents"
    LAUNCHCTL=${SUAR_LAUNCHCTL:-/bin/launchctl}
fi
PLIST="$AGENTS/$LABEL.plist"

LOOKS_INSTALLED=0
if [ -d "$ROOT/data" ] || [ -d "$RUN" ] || [ -f "$ROOT/config.toml" ]; then LOOKS_INSTALLED=1; fi

# -- checks that must pass before anything is changed -----------------------------------------

check_purge_target() {
    [ -e "$ROOT" ] || [ -L "$ROOT" ] || return 0
    [ ! -L "$ROOT" ] || fail "refusing to purge: $ROOT is a symbolic link"
    [ -d "$ROOT" ] || fail "refusing to purge: $ROOT is not a directory"
    real=$(physical "$ROOT") || fail "refusing to purge: cannot resolve $ROOT"
    home=$(physical "$HOME") || fail "refusing to purge: cannot resolve HOME"
    [ "$real" != "/" ] || fail "refusing to purge /"
    case "$home/" in
    "$real"/*) fail "refusing to purge $ROOT: it is your home directory or contains it" ;;
    esac
    [ "$LOOKS_INSTALLED" -eq 1 ] ||
        fail "refusing to purge $ROOT: it does not look like a SUAR home (no data/, run/ or config.toml)"
    if [ -e "$LOGS" ] || [ -L "$LOGS" ]; then
        [ ! -L "$LOGS" ] || fail "refusing to purge: $LOGS is a symbolic link"
    fi
}

confirm_purge() {
    [ "$YES" -eq 0 ] || return 0
    [ "$DRY_RUN" -eq 0 ] || return 0
    [ -t 0 ] || fail "--purge-data needs --yes when no one is at the terminal; nothing was changed"
    say "This permanently deletes every task, report, backup and log in:"
    say "  $ROOT"
    [ "$DEFAULT_HOME" -eq 0 ] || say "  $LOGS"
    printf 'Type the first directory exactly to confirm: '
    read -r answer || answer=""
    [ "$answer" = "$ROOT" ] || fail "not confirmed; nothing was changed"
}

if [ "$PURGE" -eq 1 ]; then
    check_purge_target
    confirm_purge
fi
if [ -n "$EXPORT" ]; then
    [ -x "$SUAR_CLI" ] || fail "--export needs the suar command; not found at $SUAR_CLI. Nothing was changed"
    "$SUAR_CLI" privacy export --help >/dev/null 2>&1 ||
        fail "this installation has no 'suar privacy export'; nothing was changed"
fi

SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/suar-uninstall.XXXXXX") || fail "cannot create a scratch directory"
trap 'rm -rf -- "$SCRATCH"' EXIT
trap 'exit 130' INT TERM
FAILED=0

# -- helpers -----------------------------------------------------------------------------------

# Run a command with a time limit, output to $SCRATCH/out. Returns its status, 124 on timeout.
limited() {
    limit=$1
    shift
    "$@" >"$SCRATCH/out" 2>&1 &
    child=$!
    ticks=0
    while kill -0 "$child" 2>/dev/null; do
        if [ "$ticks" -ge $((limit * 5)) ]; then
            kill -TERM "$child" 2>/dev/null || true
            wait "$child" 2>/dev/null || true
            return 124
        fi
        sleep 0.2
        ticks=$((ticks + 1))
    done
    status=0
    wait "$child" || status=$?
    return "$status"
}

# Succeeds when pid is a suar-supervisor process that belongs to this user.
is_supervisor() {
    owner=$(/bin/ps -p "$1" -o uid= 2>/dev/null | tr -d ' ') || return 1
    [ "$owner" = "$(id -u)" ] || return 1
    command=$(/bin/ps -p "$1" -o command= 2>/dev/null) || return 1
    case "$command" in
    *suar-supervisor*) return 0 ;;
    esac
    return 1
}

# Pids that hold the supervisor lock file open, one per line.
lock_holders() {
    [ -e "$LOCK" ] || return 0
    real_run=$(physical "$RUN") || return 0
    /usr/sbin/lsof -t -- "$real_run/supervisor.lock" 2>/dev/null || true
}

supervisor_pids() {
    for pid in $(lock_holders); do
        case "$pid" in
        '' | *[!0-9]*) continue ;;
        esac
        if is_supervisor "$pid"; then say "$pid"; fi
    done
}

wait_for_exit() {
    ticks=0
    while [ -n "$(supervisor_pids)" ]; do
        [ "$ticks" -lt $((EXIT_WAIT_SECONDS * 5)) ] || return 1
        sleep 0.2
        ticks=$((ticks + 1))
    done
    return 0
}

# -- 0. export ---------------------------------------------------------------------------------

if [ -n "$EXPORT" ]; then
    say "== Export"
    if [ "$DRY_RUN" -eq 1 ]; then
        say "would run: $SUAR_CLI privacy export $EXPORT"
    else
        status=0
        limited "$EXPORT_SECONDS" "$SUAR_CLI" privacy export "$EXPORT" || status=$?
        cat "$SCRATCH/out"
        [ "$status" -eq 0 ] || fail "the export failed (status $status); nothing was changed"
    fi
fi

# -- 1. emergency stop -------------------------------------------------------------------------

say "== Supervisor"
PIDS=$(supervisor_pids)
REQUESTED=0
if [ -S "$SOCKET" ] && [ -x "$SUAR_CLI" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        say "would run: $SUAR_CLI system stop   (cancels every open task, then exits)"
    else
        status=0
        limited "$STOP_SECONDS" "$SUAR_CLI" system stop || status=$?
        if [ "$status" -eq 0 ]; then
            REQUESTED=1
            say "Emergency stop reported:"
            cat "$SCRATCH/out"
            if ! grep -q '"unknown_effects": \[\]' "$SCRATCH/out"; then
                say "NOTE: the actions under unknown_effects may or may not have taken effect."
                say "      Check them yourself; SUAR does not retry or undo them."
            fi
        elif [ -n "$PIDS" ]; then
            say "suar system stop did not succeed (status $status):"
            cat "$SCRATCH/out"
        fi
    fi
fi
if [ -n "$PIDS" ] && [ "$DRY_RUN" -eq 1 ]; then
    for pid in $PIDS; do say "would stop suar-supervisor (pid $pid) with SIGTERM if it is still running"; done
elif [ -n "$PIDS" ]; then
    if [ "$REQUESTED" -eq 0 ] || ! wait_for_exit; then
        # No usable command, or still running after a requested stop: ask the process itself.
        for pid in $(supervisor_pids); do
            say "Sending SIGTERM to suar-supervisor (pid $pid)."
            kill -TERM "$pid" 2>/dev/null || true
        done
        wait_for_exit || true
    fi
fi
for pid in $(lock_holders); do
    case "$pid" in
    '' | *[!0-9]*) continue ;;
    esac
    is_supervisor "$pid" ||
        say "NOTE: pid $pid has the lock file open but is not a SUAR supervisor; it was not signalled."
done
REMAINING=$(supervisor_pids)
if [ -z "$REMAINING" ]; then
    say "No SUAR supervisor is running."
elif [ "$DRY_RUN" -eq 1 ]; then
    # The rest of the dry run shows what happens once the stop has worked.
    REMAINING=""
else
    say "PROBLEM: a SUAR supervisor is still running (pid $REMAINING). It was not killed."
    FAILED=1
fi

# -- 2. login item -----------------------------------------------------------------------------

# The home a login item starts, or nothing when it uses the default home.
plist_home() {
    value=$(/usr/bin/plutil -extract EnvironmentVariables.SUAR_HOME raw -o - -- "$PLIST" 2>/dev/null) ||
        value=""
    say "$value"
}

say "== Login item"
PLIST_KEPT=0
if [ -e "$PLIST" ] || [ -L "$PLIST" ]; then
    target=$(plist_home)
    MATCH=0
    if [ -z "$target" ]; then
        # A login item without SUAR_HOME starts the default home.
        MATCH=$DEFAULT_HOME
    elif [ "$target" = "$ROOT" ]; then
        MATCH=1
    elif [ -d "$target" ] && [ -d "$ROOT" ] && [ "$(physical "$target")" = "$(physical "$ROOT")" ]; then
        MATCH=1
    fi
    if [ "$MATCH" -eq 0 ]; then
        say "A login item exists but starts a different SUAR home (${target:-the default}); left alone."
        PLIST_KEPT=1
    elif [ "$DRY_RUN" -eq 1 ]; then
        [ -z "$LAUNCHCTL" ] || say "would run: $LAUNCHCTL bootout gui/$(id -u)/$LABEL"
        say "would remove: $PLIST"
    else
        if [ -n "$LAUNCHCTL" ]; then
            # Fails harmlessly when the job is not loaded.
            "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 ||
                say "The login item was not loaded."
        else
            say "Test LaunchAgents directory without SUAR_LAUNCHCTL: launchctl was not called."
        fi
        rm -f -- "$PLIST"
        say "Removed $PLIST"
    fi
else
    say "No login item is installed."
fi

# -- 3. socket and run directory ---------------------------------------------------------------

say "== Control socket"
if [ -n "$REMAINING" ]; then
    say "Left in place: a supervisor still owns it."
elif [ -d "$RUN" ] && [ ! -L "$RUN" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        say "would remove: $RUN (socket, token, lock, start record)"
    else
        rm -f -- "$RUN/suar.sock" "$RUN/token" "$RUN/supervisor.lock" "$RUN/starts.json"
        rmdir -- "$RUN" 2>/dev/null || say "Kept $RUN: it holds files that are not SUAR's."
        say "Removed the control socket and token."
    fi
else
    say "Nothing to remove."
fi

# -- 4. data -----------------------------------------------------------------------------------

say "== Data"
if [ "$PURGE" -eq 1 ] && [ -n "$REMAINING" ]; then
    say "PROBLEM: data was not deleted because a supervisor is still running."
    FAILED=1
elif [ "$PURGE" -eq 1 ]; then
    for target in "$LOGS" "$ROOT"; do
        if [ ! -e "$target" ] && [ ! -L "$target" ]; then continue; fi
        case "$target" in
        /?*) ;;
        *) fail "refusing to delete '$target'" ;;
        esac
        if [ "$DRY_RUN" -eq 1 ]; then
            say "would delete: $target"
        else
            rm -rf -- "$target"
            say "Deleted $target"
        fi
    done
else
    say "Kept: $ROOT"
    [ "$DEFAULT_HOME" -eq 0 ] || say "Kept: $LOGS"
    say "To delete it later: scripts/uninstall.sh --purge-data"
fi

# -- 5. verification ---------------------------------------------------------------------------

say "== Verification"
if [ "$DRY_RUN" -eq 1 ]; then
    say "Dry run: nothing was changed."
else
    verify() {
        if [ "$2" -eq 0 ]; then
            say "ok       $1"
        else
            say "PROBLEM  $1"
            FAILED=1
        fi
    }
    [ -z "$(supervisor_pids)" ] && result=0 || result=1
    verify "no SUAR supervisor holds the lock" "$result"
    [ ! -e "$SOCKET" ] && result=0 || result=1
    verify "control socket is absent" "$result"
    if [ "$PLIST_KEPT" -eq 1 ]; then
        say "note     a login item for a different SUAR home was left in place"
    else
        { [ ! -e "$PLIST" ] && [ ! -L "$PLIST" ]; } && result=0 || result=1
        verify "login item is absent" "$result"
    fi
    if [ "$PURGE" -eq 1 ]; then
        { [ ! -e "$ROOT" ] && [ ! -e "$LOGS" ]; } && result=0 || result=1
        verify "data and logs are deleted" "$result"
    else
        say "ok       data is kept in $ROOT"
    fi
fi

say "== Left in place on purpose (remove by hand if you want)"
say "  the SUAR source tree and its virtual environment: $REPO"
say "  model files: $REPO/.models"
say "  uv and its download cache: $REPO/.tools"
say "  built apps and helpers: $REPO/dist"
say "  files SUAR moved to the trash, and anything tasks created in your folders"
say "  packages and caches that tasks installed (cargo, npm, pip, uv): they are not SUAR's"
say "  macOS privacy permissions granted to SUAR's apps (System Settings > Privacy & Security)"
[ "$PURGE" -eq 1 ] || say "  diagnostics bundles and backups inside $ROOT"

exit "$FAILED"
