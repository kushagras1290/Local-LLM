# Local adaptation (P9)

Teach the local model from tasks you choose. It trains a small add-on (a LoRA adapter); the base
model is never changed. You pick the examples, start training and switch an adapter on. The
model has no tool for any of this.

## How to use it

    # 1. Collect examples from finished tasks
    suar adapt mark TASK                       # the task went well
    suar adapt correct TASK --step 1 --tool files.read --args '{"path": "/full/path"}'
    suar adapt correct TASK --summary "the right answer" --with-content
    suar adapt dataset list
    suar adapt dataset show EXAMPLE

    # 2. Train, then test against what is active now
    suar adapt train start --wait
    suar adapt list
    suar adapt evaluate ADAPTER

    # 3. Switch on, or back off
    suar adapt activate ADAPTER
    suar adapt rollback
    suar adapt status

Also: `dataset remove EXAMPLE` or `--task TASK`, `dataset export DIR`, `train status`,
`train cancel`, `evaluation`, `evaluate-cancel`, `show ADAPTER`, `archive ADAPTER` (deletes the
weights of an unused adapter).

## What goes into an example

- By default: your objective, your answers and the decision. **Not** file, page or command
  output, so usually only the first step is usable.
- `--with-content` adds that output, for later steps and the final answer.
- Never credentials. Deep research tasks, fixed-program tasks and steps after web evidence
  cannot be used. `mark` needs a task that succeeded.

About one family in five is held out for testing. Tasks that differ only in paths, numbers or
quoted text are one family. You need at least 8 training and 4 held-out examples.

## When an adapter may be switched on

It must, against the active setup: fail no new injection or permission case, be no worse on
reply format and task cases, and be **better** on your held-out examples. A change to the active
adapter, weights or test suite means evaluating again.

## Training conditions

Refused during memory or heat pressure, low disk, on battery, while tasks are running, or while
another job runs. While it runs, tasks that need the model fail. Pressure or unplugging stops it
with a checkpoint: `suar adapt train start --resume JOB`.

## Deleting what an example was built from

Deleting a memory removes the examples that hold it (see `memory.md`), stops or discards every
training job whose data includes one, and deletes that job's data files. A task that used a
deleted memory or a forgotten file is refused by `mark` and `correct`.

## What deletion does not reach

Removing an example does not remove what an adapter already learned. `dataset remove` names those
adapters, and `suar adapt status` lists them under `adapters_with_removed_examples`: roll back or
archive them. Export folders and evaluation reports are not changed.

## Settings (`[features.adapt]`)

| Key | Default |
|---|---|
| `iterations` / `time_limit_seconds` | 60 / 1800 |
| `memory_limit_gb` | 12 |
| `allow_battery` | false |
| `holdout_percent` | 20 |
| `min_train_examples` / `min_heldout_examples` | 8 / 4 |
| `num_layers` / `rank` / `learning_rate` | 4 / 8 / 0.00002 |
| `max_sequence_tokens` | 4096 (longer examples are skipped) |

## When something looks wrong

| You see | Meaning / do |
|---|---|
| "training was not started: ..." | Fix the reason given (power, memory, disk) |
| "... tasks are running" | Wait, or cancel them |
| "too few held-out examples" | Mark more, different kinds of task |
| Evaluation says `REJECTED` | Reasons are listed; `suar artifact ID` has the full report |
| Job `INTERRUPTED` or `CANCELLED` | Resume it |
| Job `FAILED` | Start a new one |
| `suar doctor`: adapter fails | Files changed or damaged; the base model is used. `rollback` |

## Verified, and not

- Automated tests with a stand-in trainer and model: `tests/integration/test_adapt.py`,
  `tests/security/test_adapt.py`.
- `tests/hardware/test_adapt.py` trains a real adapter on the real model. It was not run for
  this page.
- **Not verified live:** real LoRA training, its time and memory use, and whether an adapter
  makes the model better.
