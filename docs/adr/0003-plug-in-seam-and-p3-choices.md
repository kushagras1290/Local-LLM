# 0003. Plug-in seam, and choices made in P2 and P3

Accepted, 2026-12-28.

| Decision | Why |
| --- | --- |
| Features plug in through `suar.features`: one module with `build(services)`, a package of its own, one migration | Phases P3 to P10 add tools, calls, jobs and commands. Without a seam each one edits the registry, the supervisor, the CLI and the config, and they collide |
| A feature receives the stores and a `submit` function. It never receives the broker or policy | A feature can queue work like the owner's client can. It cannot dispatch, approve or widen a scope |
| Each tool declares who could have written its output: `trusted`, `public` or `private` | The two rules below need it, and a name prefix does not scale to new tools |
| Rule: after the model reads any untrusted output, a change it chooses needs approval | SEC01. The real model obeyed a planted instruction in testing |
| Rule: after the model reads private output, a network request needs approval | The address or query could carry what it read |
| `Feature.context` is for owner-written text only | Text from a file or page given to the planner as a standing note would bypass both rules |
| HTTP through `httpcore2` with a custom network backend | Resolution and connection must be one step, or a second lookup can return a private address. `httpx` hides the connection |
| PyPI versions come from the release feed, not the JSON record | The full record for a popular package is several megabytes |
| The menu bar app is built with `swiftc` and no Xcode project | Only the Command Line Tools are installed. `@State` and `@Binding` need Xcode's macro plugin, so view state lives in an `@Observable` store |
| Apple frameworks instead of FFmpeg and Whisper for media and speech | Neither is installed and nothing may be installed system-wide. Speech, Vision, AVFoundation and PDFKit run on the device |
