# Dependencies (P6-02 to P6-04)

SUAR can plan, install and verify packages for a project. Planning runs nothing. Installing runs
exactly the plan, checks the result, and reuses it next time if nothing changed.

## How to use it

    suar deps inspect ~/code/app
    suar deps plan ~/code/app --ecosystem uv --add requests --verify requests --scope dev
    suar deps install PLAN_ID --scope dev
    suar deps list
    suar deps revoke CAPABILITY_ID     # stop reusing it (does not uninstall)

The scope needs write access, the registry hosts and the deps tools:

    suar scope grant dev --root ~/code/app --write --network \
      --host pypi.org --host files.pythonhosted.org \
      --capability deps.inspect --capability deps.plan --capability deps.install

`--add` takes `name`, `name@constraint` or `name>=1`, and can be repeated. Other plan options:
`--target project|user|system`, `--registry`, `--allow-builds`, `--toolchain`.

## Ecosystems

| Name | Notes |
|---|---|
| `uv` | Project, or `--target user` (`uv tool install`) |
| `pip` | Project only, own virtualenv |
| `cargo`, `rustup` | rustup is installed inside the project |
| `npm`, `pnpm` | Project only; need `package.json` and the tool installed |
| `swiftpm` | Project only; needs `Package.swift`; names are URLs |
| `brew` | `--target system` only; no version constraints |

## What asks you first

| Case | Behaviour |
|---|---|
| Project install | Covered by the scope; manifest and lock file restored if it fails |
| `--target user` or `system` | Asks. Runs **unconfined** and **cannot be undone** |
| `--allow-builds` | Asks; package build scripts are off otherwise |
| Registry not on the built-in list | Asks; only `https` |

## What it will not do

- Retry a failed install.
- Run an install whose files or toolchain changed since planning (`PLAN_CHANGED`: plan again).
- Uninstall anything.
- Run a project's own copy of a package manager. Only Rust installed by SUAR for that project is
  used from `.suar-deps`.
- Build a local or source `pip` requirement without `--allow-builds`.

User and system installs with `brew`, `cargo`, and `uv` with `--allow-builds` run build scripts
**outside the sandbox**; the plan shows `unconfined`.

SUAR's state for a project is in `<project>/.suar-deps` (it ignores itself in git).

A model task can also ask for a small tool wrapper (`deps.wrapper`, no command of its own). It
is written to `<project>/tools/NAME/`, tested without network, and never activated.

## Settings (`[features.deps]`)

| Key | Default |
|---|---|
| `step_timeout_seconds` / `install_timeout_seconds` | 900 / 1800 |
| `probe_timeout_seconds` | 10 |

Also: `search_path`, `cache_dir`, `registries`, `rustup_init_sha256`.

## When something looks wrong

| You see | Meaning / do |
|---|---|
| Plan is blocked | A tool or project file is missing; the plan says which |
| `PLAN_CHANGED` | Make a new plan |
| `GLOBAL_INSTALL` / `SYSTEM_CHANGE` in the approval | It changes this Mac, not only the project |
| Install is "unknown" | SUAR stopped mid-way or a system install half finished. Check by hand, then `suar resolve a-... performed` or `not-performed` |
| `plan` lists unsettled installs | Resolve those first |

## Verified, and not

- Automated tests: `tests/integration/test_deps.py`. Real runs covered: `uv` installing from a
  local folder of packages, and `cargo` building offline with the installed toolchain.
- Other ecosystems are tested for planning only.
- **Not verified live:** downloads from real registries, installing Rust with rustup, `pip`,
  `npm`, `pnpm`, `swiftpm` and `brew` installs, and user or system installs.
