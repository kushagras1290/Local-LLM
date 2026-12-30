# Memory (P5)

SUAR keeps short notes, each tied to one scope. You can read, correct and delete all of them.

## What it does

| Note | How it gets there | Shown to the model as your word |
|---|---|---|
| Yours | `suar memory add` or `correct` | Yes, in tasks of that scope |
| Suggestion | The model calls `memory.remember` | No. Not searchable until you confirm it |

With each objective the model gets your own notes for that scope: preferences first, then
matches (at most 6 notes, 800 characters). Confirming a suggestion makes it searchable; it does
not turn it into your own note. Refused: empty or over-long text, control characters, anything
that looks like a credential.

## How to use it

    suar memory add "Reports go in ~/Documents/reports" --scope work --kind preference
    suar memory list --scope work
    suar memory list --state suggested      # waiting for you
    suar memory confirm ID
    suar memory search "reports" --scope work
    suar memory show ID
    suar memory correct ID "Reports go in ~/Documents/weekly"
    suar memory delete ID

`add` also takes `--kind`, `--days N` (expiry) and `--confidence`. Other commands:
`export FILE`, `import FILE [--trusted]`, `purge-all --yes`, `retention [--apply]`, `backups`,
`scrub-backups --yes`, `reindex`.

For a task to search, suggest or forget notes itself, its scope needs those tools.
`--capability` **replaces** the default list, so name everything the scope needs:

    suar scope grant notes --root ~/Documents --capability files.read \
      --capability memory.search --capability memory.remember --capability memory.forget

`memory.forget` always asks you first.

## What deletion reaches, and what it does not

`delete`, `memory.forget`, `purge-all` and retention remove the note, its earlier wordings, the
search index, and copies in memory-tool records and approval previews. In the same transaction
they remove training examples: every `--with-content` example of a task whose memory tools showed, proposed or forgot it,
and any example that contains its text (notes of 8 characters or more; the first 200 are
matched). A training job that holds a removed example is stopped or discarded with its data
files, and a task whose memory records were blanked can no longer be marked or corrected. A delete is
re-applied if you restore a backup. It does **not** reach:

- an adapter already trained on the text. `suar adapt status` lists it under
  `adapters_with_removed_examples`; roll back and archive it;
- a task that only received your note with its objective and then reworded it;
- a reworded copy, or a note shorter than 8 characters quoted in an example of another task;
- objectives and program steps you typed, which stay in task history;
- a task's final answer or summary that quoted the note, and evaluation reports;
- files a task wrote, or commands it ran, using the text;
- export files (including `adapt dataset export`), and copies made outside SUAR (for example
  Time Machine);
- SUAR's own older backups, until you run `suar memory scrub-backups --yes`.

## Settings (`[features.memory]`)

| Key | Default | Meaning |
|---|---|---|
| `max_record_chars` / `max_records_per_scope` | 2000 / 5000 | Size limits |
| `max_suggestions_per_scope` | 100 | Unconfirmed suggestions |
| `context_records` / `context_chars` | 6 / 800 | Notes sent with an objective |
| `search_results` / `search_chars` | 5 / 2400 | Search output |
| `suggested_days` / `superseded_days` | 30 / 90 | Retention; 0 keeps |
| `derived_days` / `owner_days` | 0 / 0 | Retention of confirmed suggestions / your notes |
| `embeddings` / `semantic_floor_pct` | false / 30 | Search by meaning; needs `scripts/build_helper.sh memory` |

## When something looks wrong

| You see | Do |
|---|---|
| `suar doctor`: memory index fails | `suar memory reindex` |
| A note is never used | Check `--state`, the scope, and that you added it yourself |
| `MEMORY_FULL` / `SUGGESTIONS_FULL` | Delete or confirm notes |
| Import shows only suggestions | Expected without `--trusted` |

## Benchmark

`docs/evidence/memory-benchmark.json`: 55 made-up notes, 45 queries, found in the top 5.

| Search | Exact | Variant | Paraphrase | Unrelated returned | Median ms |
|---|---|---|---|---|---|
| Words only | 1.0 | 0.58 | 0.07 | 0 | 0.09 |
| Words + stems (default) | 1.0 | 1.0 | 0.07 | 0 | 0.10 |
| + meaning, no floor | 1.0 | 1.0 | 0.57 | 5 | 47 |
| + meaning, floor 30 | 1.0 | 1.0 | 0.43 | 1 | 38 |

A small synthetic set; it does not predict results on your notes.

## Verified, and not

- Automated tests: `tests/integration/test_memory.py`, `tests/security/test_memory.py`.
- `tests/hardware/test_memory.py` passed here with the real macOS embedding helper.
- Not verified: quality on real notes, or how the real language model uses them.
