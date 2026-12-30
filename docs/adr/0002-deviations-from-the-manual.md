# 0002. Additions to and deviations from the manual

Accepted, 2026-12-28. Migrations 001-006 are the manual's text verbatim. Everything extra is in 007.

| Change | Why |
| --- | --- |
| Tables for action details, approval previews, questions, notes, retries and budget grants (007) | The reference schema has nowhere to store what the owner was shown, or to make extensions apply once |
| `scope.create`, `scope.list`, `scope.revoke` calls | The manual defines scopes but no way to manage them |
| `RESYNC_REQUIRED` error code | A client whose event cursor is unusable needs a distinct answer |
| An expired lease can still be renewed until recovery fences it | A sleeping laptop would otherwise discard the receipt of work that finished |
| After a crash, time budget is charged by elapsed time, excluding downtime; other budgets are charged in full | Charging the full hold made every interrupted Instant task unrecoverable |
| "Not performed" fails the step instead of rerunning it | RB07 forbids an automatic second send. `suar retry` is the explicit path |
| A model's change after reading content needs approval (`act_after_reading` opts out) | SEC01 requires policy to stop injection independently of the model |
| Scope folders may not overlap SUAR's state, code, environment or model | Otherwise a permitted write could rewrite the limits |
| `git init` asks | It writes hooks and config, which later run outside any sandbox |
