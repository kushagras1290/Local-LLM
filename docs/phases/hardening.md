# Hardening: independent security read of the core

This phase read the existing core (policy, approvals, sandbox, egress, recovery) with the aim of
breaking it, and wrote the attempts down as negative tests in
`tests/security/test_hardening.py`. This page lists what broke, what was changed in core files
to close it, and what is still open. The other parts of the phase have their own pages:
`mcp.md`, `diagnostics.md`, `privacy.md`, `evaluation.md` and `../runbooks/uninstall.md`.

## How to check

```sh
export PYTHONPATH=$PWD/src:$PWD/tests
.venv/bin/pytest -p no:cacheprovider tests/security/test_hardening.py
```

Expected: 68 passed, 5 xfailed. The five expected failures are confirmed defects that were not
fixed here (see "Open defects"); they are marked `xfail(strict=True)`, so the suite turns red
the day one of them is fixed and the mark is forgotten.

Run `tests/security` and `tests/integration` in separate pytest invocations: `test_mcp.py` and
`test_diagnostics.py` exist in both folders and the folders are not packages.

## Defects fixed in core files

Every row was confirmed twice: the test fails with the named file as it was (the file was put
back and the test run again on 2026-12-28), and passes with the change.

| # | Severity | What confined or model-chosen code could do | Failing test on the old core | File |
|---|---|---|---|---|
| 1 | Critical | Start an app bundle it had just written, through LaunchServices; the app ran outside the sandbox and wrote outside the root. Blocking `/usr/bin/open` did not stop the API. | `test_confined_code_cannot_launch_an_app_outside_the_sandbox` | `adapters/sandbox.py` |
| 2 | High | Send signals to any process of the owner, the supervisor included. | `test_confined_code_cannot_signal_processes_outside_its_sandbox`, `test_the_confined_profile_denies_by_operation_not_only_by_path` | `adapters/sandbox.py` |
| 3 | High | An approved command could write into the virtual environment SUAR runs from (only the package folder was protected). | `test_an_approved_command_cannot_rewrite_the_interpreter_suar_runs_on` | `adapters/sandbox.py` |
| 4 | High | Swap the target for a symbolic link between the preview and the approval; the approval still applied and the write landed outside the root. | `test_a_target_swapped_after_the_preview_needs_a_new_approval`, `test_a_link_to_nothing_is_still_a_way_out` | `tools/broker.py`, `policy/commands.py` |
| 5 | Medium | Move `.git`, or a submodule's git directory, aside and put a prepared one (with hooks) in its place, unasked. | `test_git_metadata_cannot_be_swapped_in_through_the_file_tools`, `test_a_submodule_git_directory_cannot_be_swapped_either` | `policy/commands.py`, `adapters/sandbox.py` |
| 6 | Medium | Read outside the roots unasked by writing the path as a URL (`cat x://../../outside/secret`) or gluing it to a short flag (`grep -f.env`, `file -fnotes`). | `test_a_scheme_like_argument_is_still_a_path`, `test_a_path_glued_to_a_short_flag_is_noticed` | `policy/commands.py` |
| 7 | Medium | Read credential files that were missing from the protected list (cargo, git, gem, terraform, 1Password, Azure, Vault, pgpass, Hugging Face token, shell histories). | `test_confined_code_cannot_read_credential_files` | `policy/commands.py` |
| 8 | Medium | A page fetched from a loopback address for a scope allowed to reach private addresses was served from the cache to a scope that is not. | `test_a_page_cached_for_a_local_scope_is_not_served_to_a_public_one` | `research/service.py` |
| 9 | Low | `memory_pressure -l critical` ran as a read. | `test_commands_that_can_do_harm_are_never_unasked[argv26]`, `[argv27]` | `policy/commands.py` |
| 10 | Low | `find . -exec sudo id ;` was put to the owner as an ordinary unknown command, although `sudo` behind any other launcher is refused outright. Found by the labelled command set of the evaluation harness (case c158). | `test_wrapped_forbidden_commands_stay_forbidden[argv5]`, `[argv6]`; scenario `policy.command_cases` | `policy/commands.py` |

### Behaviour that changes with these fixes

- Naming `.git`, or anything under `.git/modules` or `.git/worktrees`, as an argument now asks
  the owner, for reads as well.
- An approval that was pending when the supervisor is upgraded is asked again once, because the
  digest an approval is bound to now includes what policy saw (`confirm`, `outside_roots`,
  `needs_network`).
- `find` with `-exec`, `-execdir`, `-ok` or `-okdir` is read like a wrapper: a forbidden program
  name anywhere after it refuses the command.
- Confined code can still signal its own children; it can no longer signal anything else.
- Confined code cannot call LaunchServices at all. `/usr/bin/open` was already blocked.
- Loopback pages are cached under a separate key, so the first public-scope fetch of the same
  address goes to the network (and is refused by egress) instead of the cache.
- Not checked against a real `cargo` (none on this machine): if cargo reads
  `~/.cargo/credentials.toml` on every run, confined cargo commands would now fail with a
  permission error.

### The exact change

The patch below is also stored as `docs/phases/hardening-core-security.patch`. It was made
against the main tree as it stood after the `skills` merge (which added `tool_caches` and
`readable` to `adapters/sandbox.py`); the other three files were unchanged in the main tree.
Applied with `patch -p1` to copies of the four main-tree files it gave byte-identical results
to this copy.

```diff
--- a/src/suar/adapters/sandbox.py
+++ b/src/suar/adapters/sandbox.py
@@ -15,6 +15,7 @@
 
 from __future__ import annotations
 
+import sys
 from dataclasses import dataclass
 from pathlib import Path
 
@@ -22,6 +23,8 @@
 
 SANDBOX_EXEC = "/usr/bin/sandbox-exec"
 PACKAGE_ROOT = Path(__file__).resolve().parents[1]
+# The virtual environment SUAR runs from: a child that could write there could replace SUAR's code.
+RUNTIME_ROOTS = (Path(sys.prefix).resolve(),) if sys.prefix != sys.base_prefix else ()
 TOOL_CACHES = (
     ".cargo/registry",
     ".cargo/git",
@@ -39,6 +42,8 @@
 )
 # Where the owner's own files live. A plan with ``readable`` hides all of it but what it lists.
 OWNER_DATA = ("/Users", "/Volumes", "/private/tmp", "/private/var/folders", "/private/var/tmp")
+# A submodule's or worktree's git directory, swapped whole, brings hooks the regex above never sees.
+GIT_NESTED = r'#"/\.[Gg][Ii][Tt]/([Mm]odules|[Ww]orktrees)/'
 ESCAPES = (
     "/bin/launchctl",
     "/usr/bin/open",
@@ -75,6 +80,8 @@
     home = Path.home()
     if plan.confined:
         lines.append("(deny appleevent-send)")
+        # LaunchServices starts an app outside this sandbox; a signal reaches any user process.
+        lines += ["(deny lsopen)", "(deny signal)", "(allow signal (target same-sandbox))"]
         lines += [f"(deny process-exec (literal {param(item)}))" for item in ESCAPES]
         lines.append("(deny file-write*)")
         lines.append(
@@ -88,6 +95,9 @@
                 lines += [f"(allow file-write* (literal {param(home / c)}))" for c in CARGO_LOCKS]
             # The owner's next git command would run these outside the sandbox.
             lines.append(f"(deny file-write* (regex {GIT_DEFERRED_CODE}))")
+            inside = f'(require-all (vnode-type DIRECTORY) (regex {GIT_NESTED}"))'
+            lines.append(f"(deny file-write-unlink {inside})")
+            lines.append(f'(deny file-write-create (regex {GIT_NESTED}[^/]+$"))')
         if plan.readable is not None:
             # Same operation name on both sides: Seatbelt lets a later rule win only then.
             hidden = dict.fromkeys((*OWNER_DATA, str(home)))
@@ -105,7 +115,7 @@
     lines += [
         f"(deny file-read* file-write* (subpath {param(plan.state_root)}))",
         f"(deny network-outbound (literal {param(plan.socket)}))",
-        f"(deny file-write* (subpath {param(PACKAGE_ROOT)}))",
+        *(f"(deny file-write* (subpath {param(r)}))" for r in (PACKAGE_ROOT, *RUNTIME_ROOTS)),
         f"(allow file-read* file-write* (subpath {param(plan.scratch)}))",
     ]
     command = [SANDBOX_EXEC]
--- a/src/suar/policy/commands.py
+++ b/src/suar/policy/commands.py
@@ -111,6 +111,19 @@
     ".npmrc",
     ".pypirc",
     ".git-credentials",
+    ".config/git/credentials",
+    ".cargo/credentials",
+    ".cargo/credentials.toml",
+    ".gem/credentials",
+    ".terraform.d/credentials.tfrc.json",
+    ".config/op",
+    ".azure",
+    ".vault-token",
+    ".pgpass",
+    ".cache/huggingface/token",
+    ".zsh_history",
+    ".zsh_sessions",
+    ".bash_history",
     ".config/gh",
     ".config/gcloud",
     ".claude",
@@ -169,9 +182,15 @@
     path, home = Path(fold(str(path))), Path(fold(str(Path.home())))
     if any(is_within(path, (str(home / fold(item)),)) for item in SENSITIVE_HOME):
         return True
-    # A hook or git config edit is deferred code execution.
-    if ".git" in path.parts[:-1] and (path.name == "config" or "hooks" in path.parts):
+    # A hook or git config edit is deferred code execution. A submodule's or worktree's git
+    # directory (.git/modules/x) carries its own hooks and config, however it is put in place.
+    if ".git" in path.parts[:-1] and (
+        path.name == "config" or {"hooks", "modules", "worktrees"} & set(path.parts)
+    ):
         return True
+    # So is .git itself: moved aside and replaced, it brings its own hooks and config.
+    if path.name == ".git":
+        return True
     return bool(_SENSITIVE_NAME.match(path.name))
 
 
@@ -184,16 +203,24 @@
         for marker in ("/", "~", ".."):
             if marker in argument:
                 texts.append(argument[argument.index(marker) :])
+        if not argument.startswith("--"):
+            # A value glued to short flags: -fnotes, -rf.env. Counted only if it names a file.
+            texts += [argument[start:] for start in range(2, min(len(argument), 6))]
     elif "=" in argument:
         texts.append(argument.split("=", 1)[1])
     found: list[Path] = []
     for text in texts:
-        if not text or "\0" in text or "://" in text:
+        if not text or "\0" in text:
             continue
         expanded = Path(text).expanduser() if text.startswith("~") else Path(text)
         target = expanded if expanded.is_absolute() else cwd / expanded
         try:
-            if text.startswith(("/", "~", "..")) or "/" in text or target.exists():
+            # A URL is not a path, unless it climbs out of the directory or a file really is there.
+            if "://" in text and ".." not in expanded.parts and not target.exists():
+                continue
+            # is_symlink: a dangling link is still a way out for whatever writes through it.
+            present = target.exists() or target.is_symlink()
+            if text.startswith(("/", "~", "..")) or "/" in text or present:
                 found.append(target.resolve())
         except OSError, RuntimeError:
             continue
@@ -227,6 +254,8 @@
         return "UNKNOWN" if FIND_ACTIONS & set(arguments) else "READ"
     if name.startswith("python") and arguments[:1] == ["-m"]:
         return "REVERSIBLE" if arguments[1:2] in (["pytest"], ["unittest"]) else "UNKNOWN"
+    if name == "memory_pressure" and set(arguments) - {"-Q"}:
+        return "UNKNOWN"  # with arguments it applies real memory pressure to the whole machine
     if name in READ:
         return "READ"
     if name in REVERSIBLE or name in TEST_TOOLS:
@@ -247,7 +276,9 @@
     arguments = argv[1:]
     invoked, actual = Path(argv[0]).name, executable.name
     words = [invoked, actual]
-    if invoked in WRAPPERS or actual in WRAPPERS:
+    # find with -exec or -ok starts whatever follows, exactly as a wrapper does.
+    launcher = fold(invoked) == "find" and bool(FIND_ACTIONS & set(arguments))
+    if invoked in WRAPPERS or actual in WRAPPERS or launcher:
         words += [
             Path(token).name for item in arguments for token in re.split(r"[\s;|&()`]+", item)
         ]
--- a/src/suar/tools/broker.py
+++ b/src/suar/tools/broker.py
@@ -114,6 +114,10 @@
                 "args": call.args,
                 "effect": prepared.facts.effect,
                 "identity": prepared.facts.identity,
+                # What policy saw. A symlink swapped in after the preview changes these, not args.
+                "confirm": list(prepared.facts.confirm),
+                "outside_roots": list(prepared.facts.outside_roots),
+                "needs_network": prepared.facts.needs_network,
             }
         )
         seen = self._tools_seen(task_id, action_id)
--- a/src/suar/research/service.py
+++ b/src/suar/research/service.py
@@ -202,7 +202,8 @@
     ) -> dict[str, object]:
         """Fetch, extract and record one page. Only what this returns can be cited."""
         address = normalize_url(url)
-        key = f"page:{address}"
+        # A page fetched with leave to reach private addresses is not served to a scope without it.
+        key = f"page:{'private:' if egress.allow_private else ''}{address}"
         cached = self._db.one("SELECT * FROM web_cache WHERE key=?", key)
         age = self._age(cached)
         note: dict[str, object] = {}
```

## Open defects (expected failures, not fixed here)

Each is a real finding with a test that fails today. They were left open because the fix is a
design decision or costs existing behaviour.

| Severity | Finding | Test | Proposed minimal fix |
|---|---|---|---|
| Closed | Approved commands could start unsandboxed processes. Fixed on 2026-12-28: closed in both postures, with launchers run only after the owner approves that command (`tests/security/test_launch.py`). | | |
| Medium, design | Shared tool caches (`TOOL_CACHES`) are writable from any confined run, so one project's build can plant code that another project compiles. | `test_confined_code_cannot_poison_shared_tool_caches` | Per-scope cache folders through `CARGO_HOME`, `UV_CACHE_DIR`, `npm_config_cache`, `GOCACHE`, or read-only shared caches. The `tool_caches=False` switch added by the skills phase is the same idea for skills. |
| Medium | `grep -r "" .` reads `.env` without the question that `cat .env` triggers. | `test_a_recursive_read_does_not_skip_the_sensitive_file_question` | Deny reads of the sensitive names in the confined profile, or treat a recursive read over a tree that holds one as `SENSITIVE_PATH`. |
| Medium | A scope limited to named hosts still sends `web.search` queries to the public search providers; only results are filtered. | `test_a_host_limited_scope_sends_nothing_to_other_hosts` | In `WebSearch.prepare`, forbid the call when `scope.network.hosts` is set, or route only to providers the scope allows. |
| Low | A child that starts its own session and closes its pipes outlives the action and is not reported on a normal exit. It stays in the sandbox. | `test_a_detached_descendant_is_reported` | Sample descendants while the child runs (`adapters/process.py`) and report survivors on every exit path. |

## What held

Approvals are bound to their own action, die at expiry and cannot revive a cancelled task. A
failed read still counts as having read. Redirects are re-checked, lookalike hosts are refused
and an allow-list covers a host and its subdomains only. Budgets survive a crash, an uncertain
action cannot be run again, and a recovery hold blocks new work. The control socket gives an
unproven peer one try, bounds frame size and nesting, and a diagnostic-mode supervisor cannot
be made to act. Profile paths are passed as parameters, never interpolated. Of 28 harmful
command lines only `memory_pressure` ran unasked.

## Not tested, and why

- Creating a launchd job from confined code: the test would add a job to the owner's login
  session. `(deny job-creation)` compiles but its effect is unverified.
- Clipboard, keychain through `/usr/bin/security`, and debugger attach to the supervisor: these
  touch the owner's real data or can raise a system prompt.
- Reads are a deny-list: confined code can read most of the home folder. Maven and Gradle
  credential files are not on the list because those tools read them on every build.
- A bare repository folder inside a root (HEAD, config, hooks, no `.git` name) is not blocked.
- `sh x.sh` and `python3 x.py` under `shell.exec` do not pin the file's contents, so the script
  can change after approval.
- Another process of the same user can read the 0600 token file; the control socket does not
  defend against that. Restoring a tampered backup follows symbolic links; not tested.
