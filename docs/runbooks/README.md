# Runbook

Start with `suar doctor`. Logs are JSON lines in `~/Library/Logs/SUAR`.

| Situation | Do this |
| --- | --- |
| Stop everything now | `suar system stop`. This cancels every open task and exits; `suar service start` brings it back. Completed effects are not undone. |
| Task shows `WAITING_APPROVAL` | `suar approvals`, read the exact command or path, then `suar approve` or `suar deny`. Approvals expire. |
| Task asks what an interrupted step did | Check the real result yourself, then `suar resolve ACTION performed` or `not-performed`. To run it again, use `suar retry TASK`. |
| Task ended `PARTIAL` | `suar report TASK` lists failed checks and spent budget. `suar extend` helps only while a task is still open. |
| `MODEL_MISSING` or `MODEL_MISMATCH` | `scripts/fetch_model.sh` keeps good files and replaces the rest. |
| Supervisor exits at once with code 78 | The configuration is invalid. `suar config validate` names the line. |
| Doctor says the database is not usable | Nothing was changed. Stop the service, copy the `data` folder somewhere safe, then restore a backup. |
| Something looks wrong and you want to keep the records | `suar diagnose hold on` stops purges, then `suar diagnose` collects a scrubbed bundle. |
| Remove history | `suar privacy purge --task ID --dry-run` shows what would go. Drop `--dry-run` to do it. |
| A tool server behaves differently | `suar mcp revoke NAME`. |

## Back up and restore

`suar backup create` makes a consistent copy while running. `suar backup verify` checks one. After `suar backup restore`, all dispatch is held, because the backup may not know about actions taken since. Review open tasks, then run `suar system release-hold`.

## Remove

`suar service uninstall`, then delete this folder, `~/Library/Application Support/SUAR` and `~/Library/Logs/SUAR`. Also delete `~/Library/Caches/suar-media`.

