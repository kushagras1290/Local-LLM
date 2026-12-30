# Idle footprint (manual H09, idle part)

Run 2026-12-28 on the owner's Mac (Apple M5, 24 GB, macOS 27.2): `suar-supervisor --serve` on an
empty state folder, sampled once a minute for 30 minutes with no requests sent.

| Measure | Result |
| --- | --- |
| Resident memory after start | 65 to 72 MB |
| Total CPU time over 30 minutes | under 2 seconds |
| Child processes, including the model worker | none in any sample |
| System memory pressure | normal in every sample |

Not covered: a supervisor with stored tasks, schedules or watches; start at login; wakeups and
energy use; the menu bar app; a soak run under load.
