# Threat model

**Protected:** the owner's files, credentials and accounts, and SUAR's own policy, approvals and history.

**Trusted:** the owner at the command line, macOS, the pinned dependencies. **Untrusted:** model output, file contents, command output, build scripts, and any process SUAR starts.

| Threat | Control | Tested by |
| --- | --- | --- |
| Text in a file tells the model to act | Approval for changes chosen after reading; forged control tokens neutralized | `test_changes_chosen_after_reading_need_the_owner`, hardware injection test |
| Build script writes elsewhere, reads credentials or uses the network | Seatbelt confined posture | `test_unapproved_build_code_is_confined_by_the_os` |
| Build script plants a git hook | Seatbelt rule on `.git`, hooks and config | `test_unapproved_build_cannot_plant_git_code` |
| Forged, replayed or outdated approval | Bound to action hash, scope hash, nonce and expiry; single use; targets re-resolved | `test_changed_target_burns_the_approval` and others in `tests/security` |
| Task approves itself or edits policy | Socket and state unreachable from task processes; scopes may not cover SUAR | `test_an_approved_command_still_cannot_touch_suar`, `test_a_scope_may_not_cover_suar_itself` |
| Symlinks, `..`, other spellings of a path | Directory descriptors with `O_NOFOLLOW`; case- and Unicode-insensitive checks | `test_symlinks_cannot_lead_file_tools_out`, `test_respelled_names_do_not_dodge_the_checks` |
| Crash causes a repeated effect | Intent journal; unknown effects ask the owner | crash tests in `tests/integration` |
| A page tells the model to act or to send data | Changes chosen after reading need approval; a network request after reading private data needs approval | `test_private_data_cannot_leave_in_a_query_without_the_owner` and the policy unit tests |
| A web address reaches the local network | One resolution, every address checked, connection pinned to a checked address; redirects re-checked | unsafe-destination and DNS tests in `tests/integration/test_research.py` |
| The model invents a source or a figure | Labels, figures and links are checked by code against stored passages | `test_answers_must_rest_on_fetched_passages`, `test_search_results_alone_are_not_evidence` |
| A feature widens its own authority | Features get stores and `submit`, not the broker or policy; a feature cannot replace a core call | `tests/integration/test_features.py` |
| Confined code starts an app outside the sandbox, or signals the supervisor | LaunchServices and signals denied in the confined posture | `tests/security/test_hardening.py` |
| A link is swapped in between preview and approval | The approval covers what policy saw, not only the arguments | `test_a_target_swapped_after_the_preview_needs_a_new_approval` |
| Text the model read becomes a scheduled objective | The scheduled task counts as having read what its proposer read | `test_a_scheduled_task_carries_what_its_proposer_had_read` |
| Deleted memory lives on in training data | Deletion removes or blanks the examples and job data built from it | `tests/security/test_erasure.py` |
| One scope learns another's file names or captions | Media results are bound to the path the caller may read | `tests/security/test_media.py` |
| SUAR hears its own spoken reply and treats it as a request | What is heard while or just after speaking is not submitted | `tests/security/test_voice.py` |
| An MCP server changes its tools after approval | The approved schema is pinned; a change disables the server | `tests/security/test_mcp.py` |
| An approved command starts something outside the sandbox and reaches SUAR's token | LaunchServices, Apple events and launcher programs are closed to approved commands too; a launcher runs only when the owner approves that exact command | `tests/security/test_launch.py` |
| A recursive read opens secret files without the question | Recursive searches ask; the sandbox closes secret files to anything that reads unasked | `tests/security/test_hardening.py` |
| A build poisons a package cache another project uses | Unapproved builds get throwaway caches and cannot write the shared ones | `test_confined_code_cannot_poison_shared_tool_caches` |
| A host-limited scope leaks search words | Searching asks first | `test_a_host_limited_scope_sends_nothing_to_other_hosts` |
| Hostile output freezes the supervisor | Output caps; linear-time redaction | `test_redaction_is_linear_on_hostile_output` |

## Known limits

- **Another program running as the same user is not contained.** It can read SUAR's files and use its socket. macOS gives user processes no stronger separation without a signed app.
- **An approved command has your normal rights** inside the sandbox. Read the preview.
- **A launch you allow is not contained at all.** Whatever `open`, `launchctl` or `osascript` starts has your full rights, can reach SUAR's socket and token, and is not stopped by `suar system stop`. Your yes is the only barrier: read each command before allowing it.
- **Seatbelt is not a virtual machine.** Do not use SUAR to run code you believe is malicious.
- **Files in a writable folder can be changed by a permitted build.** Makefiles and scripts there may run later when you use them.
- **Redaction recognizes known credential formats only.** An unusual secret in a file the model reads will be stored in the task history.
- **The model can be wrong.** A report marked `evidence_only` means the cited steps ran, not that the answer is right. Use `--expect-file` where a file proves the result.
- **Injected text can still shape an answer**, even though it cannot cause a change.

## Limits of the features

- **A detached process is reported, not stopped,** and one made of macOS system programs, or that clears its environment, is not seen at all.
- **The recursive-search question covers `grep`, `rg` and `diff`.** Other unasked readers are stopped from opening secret files by the sandbox, and report an error instead.
- **Confined code can still reach macOS services** such as Spotlight search, which can reveal file names and text outside the scope.
- **A skill's list of network hosts is not enforced by the operating system.**
- **The desktop allowed-apps list does not limit a whole-screen capture.** The capture still asks first.
- **Deletion does not untrain an adapter**, and does not reach reworded summaries, files a task wrote, exports or older backups.
- **MCP pinning covers the files named on the server's command line**, not what they import. A confined server can still read most of the home folder.
- **Media text recognition keeps a cache in `~/Library/Caches/suar-media`**, outside SUAR's folders.
