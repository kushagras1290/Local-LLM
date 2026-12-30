# 0001. Runtime, process layout and confinement

Accepted, 2026-12-28.

- **Python 3.14 supervisor plus a separate MLX child.** The child loads on demand, has no network, tools or grants, and exits when idle. An idle supervisor therefore costs about 32 MB, and a model crash cannot corrupt state.
- **SQLite 3.51.3 or newer is enforced at startup.** Older versions have a WAL-reset corruption bug.
- **Every task process runs under macOS Seatbelt (`sandbox-exec`).** Command classification only decides whether to ask; Seatbelt is what stops a misjudged command. Two postures:
  - *Confined*, for anything the scope covers: writes limited to the scope's folders, credential stores unreadable, git hooks and config read-only, no network unless both scope and action need it.
  - *Approved*, for an exact action the owner approved beyond the scope: normal user rights, except SUAR's state, socket and code.
- **Cost.** `sandbox-exec` is undocumented and Apple calls it deprecated. Programs that start their own sandbox, such as `swift build`, fail inside it. If a macOS update removes it, task processes fail to start rather than run unconfined.
