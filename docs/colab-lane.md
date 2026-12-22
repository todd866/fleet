# Colab compute lane (`colab-run` and automatic routing)

Fleet can route self-contained compute jobs (Rust/Lean/Python/Node/Julia/R/make builds, tests, simulations, sweeps) onto Google Colab runtimes when your local Mac is queued, hot/throttled, on battery, or the job is expected to run longer than the duration threshold. Eligible jobs routed through `heavy-slot -- <cmd>` automatically execute via `colab-run auto -- <cmd>`, stream logs, sync changed outputs back into your worktree, and return the job's own exit code. Manual `--allow` runs via `colab-run run` / `submit` remain available for explicit allow-listed jobs and Drive checkpoints.

## Commands (`colab-run`)

| Command | Purpose |
|---|---|
| `colab-run usage [--json] [--log]` | Print live Colab compute-unit balance, hourly burn rate, active assignments, and UTC daily budget remaining. Every call appends the reading to `balance.jsonl` (below); `--log` says where, and is the path for a scheduled check that has no launchd job of its own. |
| `colab-run pace [--json] [--pool-row]` | Is the credit pool on track to run dry at the refill? Prints balance, refill date (or assumed), target CU/day, actual CU/day over the last 3 days, and `PUSH`, `ON PACE` or `EASE`; then the warm pool (sessions up and free, CU per pool-hour). `--pool-row` prints the Colab row for a token-pool pacer. |
| `colab-run pool up\|status\|down\|tick [--size N] [--json]` | Warm sessions: `up` keeps N (default and at most 2), `status` is a heartbeat, `down` stops them, `tick` brings the pool up around demand. See "Warm pool". |
| `colab-run pool report [--days N] [--json]` | Read local warm-pool usage for the last N UTC days including today (default 7). No Colab calls or state changes. |
| `colab-run predict [--json] -- <cmd...>` | The command's signature and its predicted duration and peak memory from `heavy-slot`'s history. Starts nothing. |
| `colab-run eligible [--json] -- <cmd...>` | Classify whether `<cmd>` from the current directory is eligible for automatic Colab routing (`exit 0` eligible, `exit 1` local-only). |
| `colab-run auto [--gpu X] [--pull PATH]... -- <cmd...>` | Automatically bundle the job's scope, bootstrap toolchains, run `<cmd>` on Colab, stream output, sync new/changed non-build files back, and stop the session. |
| `colab-run run --allow <path>... -- <cmd...>` | Submit a job, stream unbuffered logs + 5-min liveness heartbeats (auto-resuming on disconnect via Drive checkpoints), fetch outputs to `~/.local/state/colab-runs/<job>/out/`, and stop the runtime. |
| `colab-run submit --allow <path>... -- <cmd...>` | Return after admission and launch (`start` is an alias). |
| `colab-run watch <job> [--heartbeat S]` | Attach to a running job, stream unbuffered log lines, emit a liveness heartbeat every 5 min (default `300s`) even when quiet, and auto-resume if the runtime drops. |
| `colab-run status <job> [--timeout S] [--json]` | Print remote process state, checkpoint count, log tail, GPU utilisation, and balance/CU spend under a hard deadline (default `30s`; prints partial data + `status timed out` and exits nonzero on timeout). |
| `colab-run ps [--timeout S] [--json]` | List every live Colab session (job name, GPU, elapsed, CU spent, `alive/progressing` state) in one fast parallel table under a hard deadline (default `30s`). |
| `colab-run fetch <job>` | Pack `/content/out` and checkpoints on Colab and extract into `~/.local/state/colab-runs/<job>/`. |
| `colab-run resume <job>` | Provision a fresh runtime for a disconnected job, remount Drive checkpoints, and restart with `COLAB_RUN_RESUME=1`. |
| `colab-run stop <job> [--kill] [--fetch-timeout S]` | Check remote liveness first (refuses without `--kill` if alive and progressing in the last 15 min or GPU util > 10%), fetch `/content/out` and checkpoints best-effort (bounded time), then stop and record CU in `~/.local/state/colab-runs/ledger.jsonl`. |
| `colab-run list [--json]` | List tracked jobs in `~/.local/state/colab-runs/`. |

`colab-run submit` and its `start` alias use a free warm session for eligible, short CPU jobs in a git worktree. They return after launch and upload only the explicit allow-list. Use `watch` and `fetch` with the printed job ID as usual. Fetching completed outputs or stopping the job releases its session. Submit starts a fresh runtime if the pool is busy or the job requests a GPU, high RAM, Drive checkpoints, explicit restarts, a Git ref, or dependency installation. Pass `--no-pool` to force a fresh runtime.

Every five minutes the pool tick checks submitted jobs for their exit code and fetches finished outputs and checkpoints into the usual local job directory. Collection shares a two-minute budget across jobs. A failed collection keeps the claim for another tick. After three failed ticks or an hour since the job finished, the tick releases the claim and records `finished-unfetched` in the manifest and ledger. A later `fetch` reports that the runtime was recycled. A reclaimed runtime is recorded as `session_lost`.

### Dry-run mode

Pass `--dry-run` to `submit`, `start`, or `run` to validate the allow-list, privacy/secret rules, GPU opt-in, and daily budget without provisioning a runtime or uploading anything:

```bash
colab-run run --dry-run --dir ./sim --allow sweep.py --allow lib/ -- python sweep.py
```

`offload-target --dry-run --colab-ok` prints where a job would route right now without writing to the decision log.

### Verify a Lean branch

`colab-lean-verify [--dry-run] REPO BRANCH MODULE...` builds each named module and prints
the axiom counts for its public theorems and lemmas. For example, run
`bin/colab-lean-verify ../proofs main Unification.K41FromLedger` from Fleet for a
repository with the `lean/mathlib/Unification` layout.
Only committed files under `lean/mathlib` at that ref enter the guarded upload.
`--dry-run` prints the file list and remote Python script offline.

The verifier uses `colab-run run --prefer-pool --wait-timeout 2400` with a 1 CU estimate.
It queues for up to 40 minutes by default. Pass `--pool-fallback dedicated` to the
verifier to allow a separate CPU runtime when the pool is busy. Each job uses the ref's `lean-toolchain` and runs `lake exe cache get`
on a cold cache. A warm session keeps elan and packages keyed by toolchain and manifest.
Build and audit results stream to the terminal. If the stream drops, the verifier checks
the job manifest and remote status with up to 30 seconds between checks, then prints
any missed output from `run.log`. It waits up to 40 minutes after launch. If it cannot
confirm an exit by then, it returns nonzero and leaves the session alone. The printed
job ID works with `colab-run status`. Any failed module makes the command exit nonzero.
Only `propext`, `Classical.choice` and `Quot.sound` are accepted.

### Inputs and runtime options

- **Source:** `--dir PATH` (default: current working directory) OR `--git-ref REF [--repo PATH]` (exports tracked files at `REF` via `git archive`, never untracked files).
- **Allow-list (required):** repeatable `--allow REL_PATH` or `--allow-file FILE`.
- **Dependencies:** `--requirements requirements.txt` (relative to source root) and/or repeatable `--pip PKG`.
- **Accelerator:** defaults strictly to **`CPU`**. A GPU runtime is never provisioned unless the job explicitly passes `--gpu T4|L4|G4|A100|H100` (and optional `--high-mem`).
- **Authentication:** delegates exclusively to `colab --auth adc` (configurable via `colab.toml`). Fleet never copies, logs, or prints OAuth tokens or credential files.
- **No browser, ever (owner, 11 Dec 2026).** Every new runtime asks for Google Drive consent, and the colab CLI would open a login page and wait at the terminal. `ColabCLI.run` sets `BROWSER=false`, closes stdin and detaches from the terminal; `drivemount` turns a consent request into exit 78. A job whose Drive was only auto-enabled (`--est-cu >= 5`) carries on with local checkpoints; an explicit `--drive` fails with the reason. For unattended work pass `--no-drive` and write results to `$COLAB_RUN_OUT`.

## Concurrency and admission

Set `max_runtimes` in the `[budget]` section of `~/.config/fleet/colab.toml`. The default
is 2. Every pool and dedicated launch shares that limit. Fleet counts warm sessions
(including boots and pending stops), running dedicated jobs, and in-flight launches.
A job using a warm session counts once. Reusing it needs no additional slot.

Use `colab-run run --prefer-pool` to queue for a warm CPU session. The oldest waiting
process claims the next free session. If there is room under both limits, it starts
one more pool session. `colab-run pool status` shows the queue length (`queued` in
JSON). The pool tick includes busy sessions and live waiters in demand, up to the
pool cap. Extra sessions retire under the usual idle rules. No caller lock is needed.

With `--prefer-pool --pool-fallback dedicated`, a job that cannot take a warm session
immediately can start a dedicated runtime, subject to the same admission limit.
Plain `run` requests a dedicated runtime. `submit`, `start` and `auto` keep their
opportunistic use of free warm sessions.

`--wait-timeout SECONDS` bounds admission for `run`, `submit`, `start`, `auto`, `resume`
and `pool up` (default 300 seconds). For `run`, an explicit timeout also bounds a
separate wait for exit after launch. A full local allocation waits for capacity.
If Google refuses a new allocation, Fleet retries with exponential backoff and
jitter until the admission deadline. A warm session can still serve a waiter during
backoff. Scheduled ticks defer blocked starts to a later pass.

Coordination is local to the account's state directory (default
`~/.local/state/colab-runs`). Processes sharing it use `pool/tick.lock` for admission,
`pool/queue/` for FIFO tickets and `pool/allocating/` for pending dedicated launches.
Dead processes lose their tickets. Other machines and browser sessions can use
Google capacity outside this count. The separate `[budget] max_active_sessions`
guard still applies to reported active assignments.

## Visible liveness, fast inspection, and safe stop

- **Unbuffered streaming + 5-minute heartbeats:** Every remote job launches with `PYTHONUNBUFFERED=1` so Python stdout/stderr flushes immediately. `colab-run run` and `colab-run watch` stream output line-by-line via short kernel polls (leaving the Jupyter kernel free between polls so `status`, `ps`, and `stop` never queue behind a busy watcher cell). Every 5 minutes (`--heartbeat 300`, configurable in `colab.toml`) — even when the remote process produces no log lines — the watcher prints a heartbeat line to the local log containing `elapsed`, `alive=yes|no`, `gpu_util`, `cu_spent`, newest file size & mtime under `/content/out` and `$COLAB_RUN_CHECKPOINT_DIR`, and the last remote log line, and persists the latest snapshot to `~/.local/state/colab-runs/<job>/heartbeat.json`.
- **Bounded `status` and fast `ps`:** `colab-run status <job>` enforces a hard wall-clock deadline (`--timeout 30` by default). If the remote probe or usage query exceeds the deadline, it prints whatever partial data it has (including the last local heartbeat snapshot) followed by `status timed out` and exits nonzero (`124`). `colab-run ps` discovers active sessions and probes them in parallel under a 30s hard deadline, printing one aligned table of `JOB`, `GPU`, `ELAPSED`, `CU_SPENT`, and `STATE` (`alive/progressing`, `alive/quiet`, `dead`, `timeout`).
- **Safe `stop`:** `colab-run stop <job>` probes liveness first. If the remote process is alive and progressing (log, `/content/out`, or checkpoint mtime advanced in the last 15 minutes, **or** GPU utilisation > 10% — or a recent local heartbeat within 15 minutes shows the same when the remote probe times out), `stop` **refuses** with a clear message unless `--kill` is passed. Before stopping any runtime (even with `--kill`), `stop` always attempts a bounded best-effort fetch of `/content/out` and checkpoints into `~/.local/state/colab-runs/<job>/`, then stops the session and records the CU delta in `ledger.jsonl`.

## Checkpoint and restartability contract

Colab runtimes are ephemeral and may disconnect or be reclaimed mid-run. **Durable Google Drive checkpoints are enabled automatically for any job with `--est-cu >= 5`** (as if `--drive` were passed) unless `--no-drive` is explicitly supplied. When a long (`--est-cu >= 5`) or GPU job runs without durable Drive checkpoints, `colab-run` prints a loud `WARNING: NO DURABLE CHECKPOINTS` notice into the job log and stderr.

`colab-run` exports these environment variables to every remote command:

| Variable | Value |
|---|---|
| `COLAB_RUN_JOB` | Stable job identifier (`<job>`). |
| `COLAB_RUN_OUT` | Ephemeral runtime output directory (`/content/out`), fetched to `~/.local/state/colab-runs/<job>/out/`. |
| `COLAB_RUN_CHECKPOINT_DIR` | Durable Drive folder `/content/drive/MyDrive/colab-runs/<job>/checkpoints` when Drive is enabled (explicit `--drive` or automatically when `--est-cu >= 5`), or `/content/checkpoints` when Drive is off (synced with `~/.local/state/colab-runs/<job>/checkpoints/` on fetch/resume). |
| `COLAB_RUN_RESUME` | `"1"` when restarting after a disconnect or when prior checkpoint files already exist, else `"0"`. |
| `COLAB_RUN_GPU` | `"1"` if `nvidia-smi` succeeds on the runtime, else `"0"`. |
| `PYTHONUNBUFFERED` | `"1"` so Python prints stream immediately to `/content/out/run.log` and the local watcher. |

To be safely resumable across runtime disconnects, a job **must**:
1. Write checkpoint files inside `$COLAB_RUN_CHECKPOINT_DIR` **atomically** (write to `<name>.tmp`, flush and `os.fsync`, then `os.replace(tmp, final)`). Never truncate a checkpoint file in place.
2. On startup — especially when `os.environ.get("COLAB_RUN_RESUME") == "1"` — inspect `$COLAB_RUN_CHECKPOINT_DIR`, load the latest completed checkpoint(s), and skip already-finished units of work cleanly.
3. Be idempotent when re-invoked with the same CLI arguments and checkpoint directory.

Minimal atomic-checkpoint + resume pattern:

```python
import json, os
from pathlib import Path

ckpt_dir = Path(os.environ.get("COLAB_RUN_CHECKPOINT_DIR", "/content/checkpoints"))
ckpt_dir.mkdir(parents=True, exist_ok=True)
ckpt_path = ckpt_dir / "state.json"

start_step = 0
if os.environ.get("COLAB_RUN_RESUME") == "1" or ckpt_path.is_file():
    if ckpt_path.is_file():
        start_step = json.loads(ckpt_path.read_text())["step"] + 1

for step in range(start_step, total_steps):
    run_step(step)
    tmp = ckpt_path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"step": step}, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, ckpt_path)
```

While `colab-run watch` is attached, it polls `/proc/<pid>/stat` (zombie-safe) in short slices so the kernel stays active without blocking concurrent `status`/`ps`/`stop` calls. If the runtime disappears, `colab-run` automatically provisions `<job>-r2` (up to `max_restarts`, default `2`), remounts Drive, re-uploads the allow-listed bundle, and restarts the command with `COLAB_RUN_RESUME=1`. You can also resume manually with `colab-run resume <job>`.

## Automatic routing

With `[auto] enabled = true` (the default in `~/.config/fleet/colab.toml`), `heavy-slot -- <cmd>` automatically classifies the command and treats eligible jobs as `--colab-ok` without needing any extra flag. When `offload-target` chooses `colab`, `heavy-slot` executes `colab-run auto -- <cmd>`, streams its stdout/stderr live, returns the job's own exit code, and stops the Colab session in `finally`. LAN workers still print the `remote-run` hint and exit `75`.

When Colab is unavailable (balance under floor, UTC daily CU budget exhausted, active session limit reached, or auth failure), `heavy-slot` prints a one-line reason and falls back to running locally.

### What is eligible

Check any command without launching anything using `colab-run eligible -- <cmd>`:

- **Allowed compute tools:** `cargo`, `rustc`, `python` / `python3` (including `-m pytest`, `-m unittest`), `pytest`, `uv run`, `lake`, `lean`, `node`, `npm` / `npx` / `pnpm` (`test` or `run` scripts), `julia`, `R` / `Rscript`, `make`, plus any tools listed in `[auto] extra_tools`.
- **Shell wrappers:** `bash -c` and `sh -c` are eligible **only** when every command word inside the snippet is itself eligible (for example, `bash -c "cargo build && open x"` is refused because `open` is macOS-only).
- **Scripts run by path:** `bash run_study.sh`, `sh x.sh` and `zsh x.sh` are read, and eligible when (1) the script and every file it `source`s are in what the job uploads (tracked in a worktree; inside a state directory), and (2) every command in them passes the same rules as a `bash -c` command: network, publishing, database, macOS-only, `deny_tools`, and the path rules. `echo`, `mkdir`, `tee`, package installers and the like are glue and pass; at least one command must be an eligible compute tool, and that sets the toolchain. A path the script names widens the scope as above, and a project marker in a directory the script `cd`s into is bootstrapped too. `colab-run eligible -- bash run_study.sh` says what it found.

  Stays local, with the reason logged: a script that is untracked, or `source`s a file outside the upload, or that cannot be read (a heredoc, `eval`, `xargs`, `find -exec`, `trap`, a `${...}` holding a command, `pushd`), that runs `git`, `ssh`, `rclone`, `aws` or another remote-service tool, that `cd`s somewhere the reader cannot follow (`cd "$WORK"` for a variable it never saw set; a command name taken from a variable) or out of the job's directory, or that is started with a shell flag that reads other files (`bash -l`, `-i`, `-s`). A directory the script holds in a variable is followed where the script sets it: `ROOT="$(cd "$(dirname "$0")/.." && pwd)"` and `cd "$ROOT"`, `cd "${OUT:-results}"`. Run directly by path (`./run.sh`) it is not read yet.

  Why (owner, 11 Dec 2026): in the last seven days `bash run_study.sh` (69 h) and `bash rate_matched_all.sh` (47 h) were the largest jobs on the primary Mac after `uv run python`, and the classifier refused them as "shell execution without -c".
- **Location:** the job must run inside a git worktree, or in a directory that is a direct child of `~/.local/state` (a job's own state directory).
- **What it would upload:** only the job's scope, below. A private-data, confidential-manuscript or size rule on anything in that scope makes the job ineligible, whatever else the repository holds.
- **Never eligible (always stay local):**
  - macOS-only tools: `xcodebuild`, `swift`, `xcrun`, `codesign`, `open`, `osascript`, `lockf`, `launchctl`, `pmset`, `security`, `defaults`, `diskutil`, `mdfind`, `sips`, plus `[auto] deny_tools`.
  - Any command argument or non-system environment variable pointing under `/Volumes`, `~/Desktop`, `~/Documents`, `~/Library`, or iCloud, or to any other existing local absolute path outside the worktree (system interpreters excepted). In a state directory the rule is stricter: any path argument outside that directory, existing or not, makes the job ineligible.
  - Network or publishing commands: `git push`, `gh`, `curl` / `wget` to non-package hosts, `ssh`, `scp`, `rsync`, and package publish commands.
  - Database clients/migrations and containers: `psql`, `prisma migrate`, `docker`.
  - A scope holding a private-data path (health, patient, learner, student, financial, PII patterns) or a confidential manuscript path (`peer_review`, in any spelling), tracked or not. The reason names the file and says whether it is tracked.
  - A scope over `[auto] max_bundle_mb` (default `500` MB).
  - A state directory holding a secret-named file (`.env`, `*.pem`, `*credentials*`, ...). In a worktree such a tracked file is dropped from the bundle instead, as before.
  - A command that runs a virtual environment's interpreter by path (`.venv/bin/python`, `venv/bin/python`). It is built on this Mac, so on Colab the job would only fail. Use `uv run`, or `python3` with a `requirements.txt`.
  - Jobs with `HEAVY_SLOT_LOCAL=1`, `--now` (`HEAVY_SLOT_NOW=1`), or `REMOTE_RUN=1`.

`nice -n 10 <cmd>` is classified as `<cmd>`: the prefix is skipped and everything after it is checked as if it were the command.

### What a job uploads (its scope)

Owner, 11 Dec 2026: "the infrastructure should automatically look at the job and be like, can this just go to Colab?" The classifier looks at where the job runs, not at the whole repository:

- **In a git worktree:** the project's own subtree, meaning the nearest directory from the working directory up to the worktree root that holds a project marker (`lakefile.lean`, `lakefile.toml`, `lean-toolchain`, `Cargo.toml`, `pyproject.toml`, `package.json`, `requirements.txt`, `Makefile`), or the working directory itself when none does. It never goes above the worktree root. Only tracked files are uploaded. A path the command names inside the worktree but outside that subtree (for example `../tools/helper.py`) is added, and the bundle root widens only as far as it must to hold both.
- **In a state directory** (a direct child of `~/.local/state`): that directory alone, minus build and cache directories. Path arguments inside it are fine; one outside it makes the job ineligible.
- **The repository's name is not evidence.** Every application has a `<name>-private` working repository, so a name like that no longer refuses a job. What is inside the scope still does: the private-data rules read each file's path from the worktree root, and from any worktree that encloses it, so a subtree such as `medical/` or `peer_review/` keeps its name even when it is, or sits inside, its own repository.

A job started at a repository's root therefore uploads the whole repository, and one private-data file anywhere in it keeps that job local. Starting the same job from the project directory that holds the code narrows the scope to that project.

If `colab-run auto` cannot pack what routing approved (a secret inside a file, say, which is found by reading content at pack time), it exits `76` before any session exists, and `heavy-slot` runs the job locally instead of failing it.

### Kill switch

To disable automatic Colab routing globally across `heavy-slot` and `offload-target`, set the kill switch in `~/.config/fleet/colab.toml`:

```toml
[auto]
enabled = false
```

When `enabled = false`, only jobs explicitly passing `--colab-ok` (or `HEAVY_SLOT_COLAB_OK=1`) can route to Colab.

### How to keep a job local

- **One run:** `HEAVY_SLOT_LOCAL=1 heavy-slot -- <cmd>` (or `heavy-slot --now -- <cmd>` for an owner-requested immediate local run).
- **Whole repository, or one project in it:** create an empty `.colab-deny` file at the repository root, or in the project directory. A job is kept local when the marker is in its working directory or anywhere between it and the worktree root.
- **Specific tool:** add it to `[auto] deny_tools = ["make"]` in `~/.config/fleet/colab.toml`.

### What goes up and what comes back

- **Upload bundle:** `colab-run auto` packs the job's scope (above). Inside a git worktree that is the tracked files of the project's subtree, plus any tracked file under a path the command names in the same worktree, minus `.git` and minus `colab_guard`'s secret and private path patterns. In a state directory it packs that directory's tree under the size cap. The same private-data and size screen that routing applies runs again at pack time, the secret-content scan refuses embedded keys/tokens, and your working directory is preserved remotely.
- **Toolchain bootstrap:** detected automatically from project markers in the job's directory, its project root and the bundle root (and each directory a script run by path `cd`s into), and from the classified tool (`Cargo.toml` → minimal `rustup`; `lakefile.*` / `lean-toolchain` → `elan` + pinned toolchain; `requirements.txt` / `pyproject.toml` → `pip`/`uv`; `package-lock.json` → `npm ci`; `pnpm-lock.yaml` → `pnpm`; plus `.colab-run-setup` at the bundle root if present). Nothing is cached between one-shot sessions; a warm pool session holds its toolchains between jobs (below).
- **Return path:** before upload, `colab-run auto` records a manifest of `(path, size, sha256)`. After the command finishes, every new or changed file in the remote job tree is packed, downloaded, and unpacked to the same relative path in your local worktree — **excluding** build-output directories (`target/`, `node_modules/`, `.lake/`, `__pycache__/`, `dist/`, `build/`) and anything matched by the repo's `.gitignore`, unless explicitly requested with `--pull <rel-path>`.
- **Conflict safety:** `colab-run auto` never overwrites a local file that changed locally since upload; it writes the remote result beside it as `<file>.colab` and prints a warning.
- **Ledger:** every auto run records `auto: true`, the routing `reason`, `bytes_uploaded`, and `bytes_downloaded` in `~/.local/state/colab-runs/ledger.jsonl`.

## Routing (`heavy-slot` and `offload-target`)

An eligible job (automatically when `[auto] enabled = true`, or explicitly via `--colab-ok` / `HEAVY_SLOT_COLAB_OK=1`) routes to Colab when `offload-target` sees at least one trigger **and** Colab passes availability checks:

1. Local `heavy-slot` queue has `>= N` live waiting jobs (`queue_threshold`, default `2`, configurable in `colab.toml` or `OFFLOAD_COLAB_QUEUE_THRESHOLD`), **or**
2. This Mac is hot (`chipC > 60°C` when not locked-and-unused) or thermally throttled (`thermal != nominal`), **or**
3. This Mac is on battery, **or**
4. The caller sets `HEAVY_SLOT_EST_MIN` above `est_min_threshold` minutes (default `10` min, configurable in `[routing] est_min_threshold` or `OFFLOAD_COLAB_EST_MIN_THRESHOLD`),
5. **Size bias** (auto-eligible jobs only): the job is predicted to run `size_bias_min` (default `20`) minutes or more, or to peak at `size_bias_rss_mb` (default `6000`) MB or more, whatever this Mac is doing right now. Predictions come from `heavy-slot`'s history of the same command (below), **or**
6. **Pace** (auto-eligible jobs only): the credit pool is under pace (`colab-run pace` says `PUSH`), so every auto-eligible job goes, **or**
7. **Warm pool** (auto-eligible jobs only): a pool session is up and free, so even a short job such as `lake build`, which never qualifies on duration, starts on Colab in seconds.

AND Colab passes the daily CU budget, balance floor, active session limit, and auth checks. For 5 and 6 the balance above the floor must also cover the job's estimated CU `size_bias_cu_margin` times over (default `2`), and so must the rest of today's daily budget. Otherwise the job falls back to the logic for 1–4.

Every routing decision is appended as one compact JSONL line to `~/.local/state/fleet/routing-decisions.jsonl` (overridable via `OFFLOAD_DECISION_LOG` or `[routing] decision_log`) with timestamp, host, label, `target`, `exit_code`, `reason`, `triggers`, `colab_ok`, `auto_eligible`, `auto_reason`, `est_min`, queue/thermal/power readings, and the size bias's `signature`, `predicted_min`, `predicted_rss_mb`, `size_bias` (true or false) and `pace_state`. A row with `session_slots_full` also carries the memory reading (`mem_used_mb`, `mem_total_mb`, `mem_would_exceed`) and `slot_waited_s`; a row sent to Colab because a warm session was free carries `pool_free`.

`auto_reason` is on every row and says why auto routing answered as it did for this command: the classifier's reason (`eligible (lean); scope: project subtree .`, or the rule that refused the job), or why nothing was classified (no command was passed, an explicit `--colab-ok`, the kill switch). `tools/colab-eligibility-replay` groups the log by it:

```sh
python3 tools/colab-eligibility-replay                    # busy-or-queued jobs Colab could have taken, by reason
python3 tools/colab-eligibility-replay --labelled --raw   # labelled rows only, exact reason strings
python3 tools/colab-eligibility-replay --before main --anon --probe '<dir>::<command>'   # a probe, before and after
```

It reads the log and calls `classify`; it starts no Colab session.

### Size bias: route big jobs by what they are, not by how busy the Mac is now

Owner, 11 Dec 2026: "often it's like, oh, the Mac's not busy, so we'll send it to the Mac. But then subsequently the Mac is busy. So once the job is bigger than a certain size, it should probably bias towards going there anyway given how much of a credit pool we have versus our usage rate."

**How big a job is predicted.** `heavy-slot` writes one line to `~/.local/state/heavy-slot/jobs.jsonl` for every job that ends. Each command gets a **signature**: the executable, the script or code file it names, its flags and named targets, with numbers, `flag=value` values, data files and directories removed. `surrogate.py 0 out.jsonl 640` and `surrogate.py 0.2 other.jsonl 640` are both `surrogate.py`, so they share a history. The prediction is the median of the last 20 normal exits of that signature from the last 90 days: duration (`end - start`) and peak memory. With no history, the caller's `HEAVY_SLOT_EST_MIN` gives the duration and memory stays unknown; with neither, the size is unknown and there is no size bias. `colab-run predict -- <cmd>` shows what a command resolves to.

**Peak memory of the whole tree.** `maxrss_mb` in `jobs.jsonl` is the largest single process: a multiprocessing job with 8 workers at 2.7 GB each was logged at 2,783 MB while it held about 22 GB resident. From 11 Dec 2026 `heavy-slot` also records `tree_rss_mb`, the peak summed RSS of the job and every one of its descendants, sampled with `ps` every 2 s from start to reap (shared pages count once per process, so it overstates a little, which is the safe side). The prediction uses `tree_rss_mb` when a past run has it and `maxrss_mb` otherwise. Lines written before that day have no `tree_rss_mb`.

**When it applies.** An auto-eligible job goes to Colab when its predicted duration reaches `size_bias_min` (default `20` min) or its predicted peak reaches `size_bias_rss_mb` (default `6000` MB), whatever the Mac's queue, heat or power. It needs Colab's balance above the floor to cover the job's estimated CU (`predicted minutes / 60 × cu_per_hour_cpu`) at least `size_bias_cu_margin` (default `2`) times over; a job whose estimate the pool cannot afford runs on today's logic. A GPU is never added: the job goes up as CPU unless it asked for one.

**When every Colab session slot is taken** (Colab allows about 3; the log shows `Colab session limit reached (3/3)`):

- The job would take this Mac past `mem_guard_frac` of its memory (default `0.85`: predicted peak plus what is in use now): it **waits for a Colab slot**, polling the live session count every 60 s for up to `size_bias_slot_wait_min` (default `30`). The wait ends as soon as a slot frees, when Colab refuses for another reason (the daily budget), or when the `heavy-slot` that asked for the decision is gone.
- Otherwise, or when the wait runs out: the job **runs here at background priority**, as an in-use Mac's jobs do now (`--now` lifts it, at the owner's say-so).

### Pace of the credit pool: run dry at each refill

Owner, 11 Dec 2026: "ideally I want to see a burn rate where we're running out at the end of each month, or at least projected to." A monthly grant is meant to be spent by the month's end, and most of one was still sitting there eleven days in.

Three files in `~/.local/state/colab-runs/` hold what is known, and nothing here needs a launchd job:

| File | What it holds |
|---|---|
| `balance.jsonl` | One `{at, balance_cu, rate_per_hour, active}` row per reading: every `colab-run usage` call, every launch and stop, and every routing decision that reads the balance (a cached reading is logged once). |
| `refills.jsonl` | `{at, size_cu}` of each refill seen: a balance that rose by 500 CU or more between two readings. Spending only lowers a balance, so no ledger entry can account for a rise. |
| `pace-state.json` | The current state and when it began, so "PUSH for 48 hours" can be said. |

- **Refill date.** The most recent refill seen sets it: the next one is projected one calendar month later. Until one is seen, `[budget] refill_day` (day of month, UTC) in `colab.toml` is used. Unset, the date is **assumed** to be 30 days after the first reading, and every `colab-run pace` output says `refill date assumed`.
- **Target:** `(balance − end_of_cycle_floor_cu) / days_to_refill`. `end_of_cycle_floor_cu` (default `50`) is what should be left when the refill comes.
- **Actual:** the burn over the last 3 days, the higher of the ledger's `cu_spent` and the net fall in `balance.jsonl` (rises do not count).
- **State:** `PUSH` under 90% of target, `EASE` over 110%, `ON PACE` between.
- **The floor ramps.** `balance_floor_cu` (default `600`) is the mid-cycle guard. Over the last 7 days of a cycle it falls linearly to `end_of_cycle_floor_cu`, so the pool can reach nearly zero; every launch and routing check uses the ramped floor.
- **Pace drives routing.** Under `PUSH` the size-bias thresholds shrink with the shortfall (`actual / target`, not below 5 minutes or 2,000 MB) and the queue and heat triggers stop being required: every auto-eligible job goes to Colab, still within the daily budget, the floor and the session limit. Under `ON PACE` and `EASE` the current thresholds apply. The state is on every routing row as `pace_state`.
- **GPU stays opt-in.** CPU runtimes cannot spend 2,000 CU a month: at about 3 concurrent sessions they cost a small fraction of that. So when `PUSH` has lasted 48 hours, `colab-run pace` also prints the shortfall as GPU-hours on L4 and A100, using rates from the ledger's GPU runs where they exist and marking the others `estimate` (`[budget] cu_per_hour_gpu`). That is a number to fill with GPU work chosen on purpose (`colab-run auto --gpu L4 -- <cmd>`); nothing adds `--gpu` to a job.

```sh
colab-run pace            # balance, refill date (or assumed), target and actual CU/day, state
colab-run pace --json     # the same as data, with gpu_hours once PUSH has lasted 48 h
```

**`pool-pace`.** A pacer for the AI token pools can take Colab as one of its rows, so the credit pool is paced with the rest. It lives outside this repository and its path is `[pool] pace_hook` in `colab.toml`; nothing here is written for it. `colab-run pace --pool-row` prints the row it needs, with `left%` measured against the plan's grant (`[budget] grant_cu`) and the end floor:

```sh
colab-run pace --pool-row
# {"colab": {"left_pct": 83.6, "balance_cu": 1667.0, "grant_cu": 2000, "end_floor_cu": 50.0,
#            "reset": "2027-01-03", "verdict": "PUSH", "hook": "<[pool] pace_hook>"}}
```

Give the pacer one entry that shells out and maps those fields:

```python
"colab": json.loads(subprocess.run(["colab-run", "pace", "--pool-row"], capture_output=True, text=True, check=True).stdout)["colab"]
# left% = left_pct, reset = reset, verdict = verdict
```

## Warm pool

Owner, 11 Dec 2026: "couldn't we just keep an instance spooled up with the right stuff loaded?" A one-shot session pays a bootstrap on every job: a new runtime, elan, the Lean toolchain, Mathlib's oleans. A pool session is already past all that, so a short job (an agent's Lean build above all) starts in seconds.

```sh
colab-run pool up [--size N]   # keep N warm sessions (default and at most 2); prints boot time and cache steps
colab-run pool status [--json] # a heartbeat, plus today's on-hours, idle-hours, and the busy-hour profile
colab-run pool report --days 7 # daily session-hours, CU, jobs, busy minutes, utilisation, CU/job and fallbacks
colab-run pool down            # stop them and record what each spent
colab-run pool tick            # one idempotent pass: demand now, the hour-of-week profile, up / down / recycle
```

- **Session.** A high-memory CPU runtime named `pool-N`. The cap is the smallest of 6, `[pool] max_size`, `[budget] max_runtimes` and one less than `[budget] max_active_sessions`. Dedicated jobs can wait when the pool fills the local limit.
- **Toolchain cache** (`[pool] cache_repos`, `drive_cache_dir`). For each repository named in `colab.toml`, an archive in Google Drive (`MyDrive/colab-runs/pool-cache/<key>.tar.gz`) holds elan with the pinned Lean toolchains, Mathlib's built `.lake` (its packages after `lake exe cache get`), rust and a uv cache. The key is the content of the repository's `lean-toolchain`, `lake-manifest.json`, `rust-toolchain` and `uv.lock`, so a changed pin is a new archive and gets built the next time a session needs it. The first session builds an archive on Colab (it uploads what the repository pins against, bootstraps, and writes the archive to Drive); every session after that restores it in minutes. A job whose repository is not in the list still uses the pool; it bootstraps its own toolchain on the first job and the session keeps it.
- **Without Drive.** If the non-interactive mount fails, the pool installs elan and the pinned Lean toolchain in the runtime. Mathlib projects run `lake exe cache get` before their first build. Later jobs reuse the checkout and its `.lake` while that runtime lives. Status shows “no Drive: builds kept in memory only” and JSON reports `drive: false`. Stopping or reclaiming the runtime discards those builds.
- **Dispatch.** `colab-run auto` claims a free session for a CPU job inside a git worktree. It uploads only the files that changed since that session's last sync of the repository: the same scoped file set a one-shot job uploads, with the same private-data and secret rules, minus the files whose content the session already has (a file deleted or untracked since is removed there). It runs the command, streams the log, returns new and changed files through the same manifest diff, and removes what the job left outside the build directories, so the tree is as synced as it was. The session stays up. One job runs on a session at a time; when none is free the job takes the one-shot path.
- **Build tree.** With Drive mounted, stopping a session, and every successful job (at most once an hour per repo), archives that work tree's `.lake/build` plus the lake trace and `lake-manifest.json` into the Drive cache, keyed by repo and by the toolchain/manifest hash. The file is written to `.part` and renamed into place. An archive over `[pool] build_max_gb` (default 3) is skipped and logged; the newest two per repo are kept. Provisioning restores the newest match into the work tree before the session is marked free, so the next build is the changed modules.
- **Tick.** `colab-run pool tick` is idempotent. It keeps one CPU session free when a Colab-eligible job was routed in the last 30 minutes, a pool job is running, the heavy slots are all held with jobs queued, the current hour-of-week is busy, or a busy hour starts within 10 minutes. A second session, up to `max_size`, comes up when two or more eligible jobs are waiting or running. A free session idle past the pace limit (`push_idle_min` 60, `on_pace_idle_min` 30, `tick_ease_idle_min` 15) stops, unless this hour or the next is busy. Within 30 minutes of `max_age_min`, and while demand holds, the replacement is started before the old session stops, and the pool never goes past `max_size`. The tick never starts a GPU and never treats a health or medical path as demand. Each up, down and recycle is a line in `pool/decisions.jsonl`. An hour-of-week is busy when both of the last two weeks had eligible work in it (`pool/profile.json`).
- **Tick timeouts.** Foreground Colab calls share a 55-second tick budget. The tick hands Drive mounting, cache builds and restores to a detached worker. A session stays `booting` until a heartbeat reads its worker's result. Only one worker provisions at a time. The first cache build has an hour, and each restore has ten minutes. Overlapping ticks skip immediately, and a dead owner releases its lock automatically. Stop-time archives share a deadline 45 seconds from the start of the tick. A timed-out stop leaves the session `stopping` for the next tick to check and retry.
- **One-shot cleanup.** Each tick spends up to 30 seconds checking this Mac’s job manifests against live sessions. If an attached `auto` watcher has died, the tick tries to save changed work-tree files as `<job>/return.tar.gz` alongside the usual outputs and checkpoints, then stops the runtime and records `orphan_stopped`. Auto jobs launched before watcher PIDs were recorded stay untouched. A detached `submit` gets an hour from the remote exit marker to fetch its final outputs. After that the tick collects them best-effort, stops the runtime and records `finished_unfetched_stopped`. Running GPU jobs and sessions without a matching local manifest stay up.
- **Health.** There is no daemon inside the process, and nothing keeps an idle runtime busy. Every pool command except `report` and every pool job is a heartbeat. A session Colab reclaimed is closed in the ledger and replaced when the pool is next asked for its size. A session older than `[pool] max_age_min` (default 720) is recycled between jobs. While `colab-run pace` says `EASE`, a heartbeat still stops a session with no job for `ease_idle_min` (default 30) and scales the pool to 0. `pool status` shows today's on-hours, idle-hours and the busy-hour profile. A down slot's provisioning error expires on the next completed tick or after an hour.
- **On demand.** When `colab-run auto` takes the one-shot path because no pool session is free or booting, it starts one CPU session in the background for the jobs that follow. The job in hand does not wait for that boot.
- **Measure.** The ledger's `pool` rows carry each session's idle CU and each job's CU. `colab-run pool status` and `colab-run pace` print CU per pool-hour from them.
- **Report.** Overlapping uptime samples count once per slot. Two concurrent sessions contribute two pool-hours per hour. Time splits at midnight UTC. Jobs and CU count on the day recorded. A served job is a closed pool job, including a failed exit. Busy time runs from launch to the recorded remote exit or, if unavailable, job closure. JSON lists unclosed jobs separately. CU includes idle and job charges once each, using the pool ledger's attribution. Account balance changes alone cannot isolate the pool when other runtimes overlap.
- **Coverage.** Totals cover recorded activity. `-` means unavailable or an undefined ratio. JSON uses `null` and lists missing records in `missing`. The `fresh` column counts fallback decisions and shows the most frequent reason. `submit` and `auto` write the same redacted reasons they print to `pool/events.jsonl`. JSON gives the start of coverage in `fallbacks_since`.

**Does a long-lived runtime driven only through the `colab` CLI comply?** (read 11 Dec 2026) The [Colab FAQ](https://research.google.com/colaboratory/faq.html) and the paid-plan terms do not forbid it, with one condition this pool is built around.

- *How the runtime is driven.* "The following are disallowed from managed Colab runtimes running free of charge, without a positive Colab compute unit balance ... remote control such as SSH shells, remote desktops". "You can remove these types of restrictions by purchasing one of our paid plans here and maintaining a positive compute unit balance." The pool uses only `colab new`, `exec`, `upload`, `download`, `drivemount`, `status`, `stop`: no SSH, tunnel, remote desktop or proxy. Disallowed on every runtime: "file hosting, media serving, or other web service offerings not related to interactive compute with Colab", "connecting to remote proxies", "using multiple accounts to work around access or resource usage restrictions". Running builds is none of those.
- *The condition: the runtime's life is Google's to set.* "Virtual machines are deleted when idle for a while, and have a maximum lifetime enforced by the Colab service." "Colab prioritizes interactive compute. Runtimes will time out if you are idle." "In general, notebooks can run for at most 12 hours." The terms add "you will not ... access the Paid Service other than by means authorized by Google", and Google "may ... reduce usage limits to zero or effectively ban" an account that breaks them. So the pool never runs a busy loop or a dummy cell to hold an idle runtime open: that would be working around a limit Colab sets, and "idle timeouts only apply if code execution terminates" is not a licence to keep one terminating nothing. An idle session is left idle; when Colab deletes it, the next heartbeat closes it and `pool up` restores a new one from the Drive cache. That is why the cache exists and why `max_age_min` recycles a session between jobs.
- *What is not settled.* Colab "does not publish these limits", so how long an idle session survives is not known here and decides how warm the pool really is between jobs. The consumer terms page returned 403 to an automated reader and was not read; what is quoted is the FAQ and the older paid-plan agreement (`colab.research.google.com/pro/terms/v1`). And an idle session still spends compute units: under `EASE` the pool is scaled to 0, and `pool status` shows what each session has cost.

## Guardrails

All guardrails are configured in `~/.config/fleet/colab.toml` (template: [docs/examples/colab.toml](examples/colab.toml)):

1. **Per-day CU budget (UTC):** default `100.0` CU/day summed from `~/.local/state/colab-runs/ledger.jsonl`. Refuses launches and Colab routing once spent (or `spent + --est-cu`) reaches the cap.
2. **Balance floor:** default `600.0` CU reserve, the mid-cycle guard. It ramps down to `end_of_cycle_floor_cu` (default `50.0`) over the last 7 days before a refill (see "Pace of the credit pool"). Refuses with a clear error message if the live/cached balance drops below the floor or cannot be read.
3. **Explicit GPU opt-in:** default runtime is always `CPU`. `--gpu` must be explicitly passed and in `allowed_gpus`.
4. **Explicit allow-list and private-data refusal:**
   - Every upload requires explicit `--allow` relative paths (implicit full-directory upload is refused).
   - Protected roots (`~`, `Desktop`, `Documents`, `Library`, `Pictures`, `Movies`, `Music`, `Downloads`, `~/.ssh`, `~/.config`, `/etc`, `/Volumes`, plus `deny_roots`) are unconditionally refused.
   - Symlinks escaping the source root and `..` traversals are refused.
   - Private/sensitive paths and filenames (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `*credentials*`, `*secret*`, health/medical/patient data, learner/student/gradebook data, financial/PII data, plus `deny_patterns`) are refused even if named in `--allow`. Paths naming a confidential manuscript (`peer_review`, `peer-review`, `PeerReview`) are refused the same way.
   - Text files are scanned for embedded secret material (PEM private keys, AWS/GitHub/API keys, OAuth refresh tokens) before packing; error messages name the file and rule only, never the matched value.

## Eligibility replay, 11 Dec 2026

Why a busy Mac kept jobs Colab could have taken. `tools/colab-eligibility-replay` read the last 3,000 routing decisions and classified five probe commands twice: with the classifier at revision `a913808` (before) and with this checkout (after). "Busy or queued" means a Colab trigger fired or the heavy-slot queue was at its threshold; "not eligible" means `colab_ok` was false. Colab's balance and budget are not probed for an ineligible job, so `colab_available` on those rows only means it was not ruled out. Probe directories and hosts are anonymised (`--anon`).

```
log: ~/.local/state/fleet/routing-decisions.jsonl (last 3000 rows)
rows: 3000  (2026-12-02T15:21:49+00:00 .. 2026-12-10T23:40:36+00:00; hosts: 1 host(s))
routed to colab: 117
busy or queued, colab_available, not eligible: 1122 (of which labelled by the caller: 174)
by reason:
     948   84.5%  not logged (the row predates auto_reason)
      76    6.8%  tool not in the eligible allow list
      39    3.5%  private-data rule on a file in what would be uploaded
      31    2.8%  argument names a local path outside the job's directory
      15    1.3%  argument or variable names a protected root (/Volumes, Desktop, Documents, Library)
       6    0.5%  macOS-only tool
       5    0.4%  repository name matched a private-data keyword
       2    0.2%  outside a git worktree and not a job directory under ~/.local/state
probe commands (classify only; no Colab session):
  (probe 1) :: lake build X
      before: ineligible: repository name matched a private-data keyword
      after : eligible: eligible
  (probe 2) :: python3 x.py
      before: ineligible: private-data rule on a file in what would be uploaded
      after : ineligible: private-data rule on a file in what would be uploaded
  (probe 3) :: python3 x.py
      before: ineligible: private-data rule on a file in what would be uploaded
      after : ineligible: private-data rule on a file in what would be uploaded
  (probe 4) :: uv run -q --with numpy --with scipy python -I surrogate.py 0 out.jsonl 640
      before: ineligible: outside a git worktree and not a job directory under ~/.local/state
      after : eligible: eligible
  (probe 5) :: lake build
      before: eligible: eligible
      after : eligible: eligible
```

What it shows:

1. **Most of the held rows never named a command.** Of the 1,122, only 174 carry a label, which `heavy-slot` sets on every call, with the command after `--`. The other 948 have neither a label nor a reason, which is what a call with no command leaves: the `offload-heavy` guard runs `offload-target` with no arguments before printing a hint. Those rows are probes, not jobs Colab missed, and until `auto_reason` they could not be told from refused jobs. `--labelled` counts the labelled rows alone:

   ```
   busy or queued, colab_available, not eligible: 174 (of which labelled by the caller: 174)
   by reason:
         76   43.7%  tool not in the eligible allow list
         39   22.4%  private-data rule on a file in what would be uploaded
         31   17.8%  argument names a local path outside the job's directory
         15    8.6%  argument or variable names a protected root (/Volumes, Desktop, Documents, Library)
          6    3.4%  macOS-only tool
          5    2.9%  repository name matched a private-data keyword
          2    1.1%  outside a git worktree and not a job directory under ~/.local/state
   ```

2. **What the 174 were.** 76 name a tool outside the allow list: 26 start with `nice`, 37 run a shell script by path (`verify.sh`, `bash tests.sh`), the rest are `echo`, `tail`, `grep` and the like. 44 hit a private-data rule: 31 for one file path, a Markdown rule file with `clinical` in its name, and 5 for a `<name>-private` repository name. 15 are one inherited variable pointing at a browser cache under `~/Library`. 10 run a `.venv/bin/python` by path.
3. **Probe 1, a `<name>-private` repository running `lake build`:** refused before by its own name, eligible now. Nothing inside it is private data; the file rules still apply.
4. **Probe 4, a job in its state directory:** refused before for not being in a worktree, eligible now.
5. **Probe 3, a job inside a `medical/` subtree:** refused before for an unrelated file elsewhere, refused now for its own path. The rule that matters is the one on what would be uploaded.
6. **Probe 2 is unchanged, and should be.** The job starts at the repository's root, so its scope is the whole repository, and a tracked clinical file sits in it. It stays local until the job is started from the project directory that holds the code. The reason now says whether the offending file is tracked.

Two further causes showed up in the labelled rows and are fixed here. `nice -n 10 <cmd>` is now classified as `<cmd>` (26 jobs; what follows is checked in full, so no guard is relaxed). A command that runs a virtual environment's interpreter by path (10 jobs) is now refused with that reason: `.venv` is built on this Mac, so on Colab such a job only failed, after spending compute units.

What still keeps jobs local, by count in the labelled rows: a file whose *name* matches a private-data keyword, whether or not it holds private data (31, one path), and an inherited variable under `~/Library` (15). None of those is loosened here. The first may still refuse a job that starts at that repository's root; renaming the file, or moving it out of the tree, is the repository's fix.

The third cause, shell scripts run by path (37), is addressed since: `bash <script>` is now read and is eligible when the script and what it sources are in the upload and every command in them passes the `bash -c` rules ("Scripts run by path", above).

Rules that did not change: the health, patient, learner, financial and PII path rules, secret scanning, protected roots, `.colab-deny`, the network, publish, database and container refusals, explicit GPU opt-in, and the budget and floor.

## Launchd / registry note

`docs/launchd/com.example.colab-pool-tick.plist` runs `colab-run pool tick` every 5 minutes (`StartInterval` 300, no `StartCalendarInterval`). It is not loaded by this change. It belongs on the Mac that holds the Colab ADC and the pool state. Replace `REPLACE_HOME`, then add a registry line:

```tsv
com.example.colab-pool-tick	HOST	Every 5 min: colab-run pool tick, CPU only, around demand	fleet	2027-03-11
```

No other launchd job is required for the Colab lane: `colab-run`, `colab-run pace` and `offload-target` run on demand, `fleet morning` already records Colab balance/burn on its existing UTC schedule (`[compute]` in `morning.toml`), and every `colab-run usage` call (with or without `--log`) appends to `balance.jsonl`, so that check is what gives the pool its daily reading. `pace-state.json` and `refills.jsonl` are written by the same calls.

If an optional daily maintenance timer (for example, auditing stale sessions or refreshing the usage cache) is added later, schedule it in **UTC** through `bin/utc-daily` on `StartInterval` (never `StartCalendarInterval` with an hour) and add a `jobs.tsv` registry line following the standard format with a ~90-day review date (e.g. `2027-02-28` from `2026-11-30`):

```tsv
com.example.colab-lane-audit	primary	02:15Z refresh Colab usage cache and alert on orphaned sessions	fleet	2027-02-28
```

### Overlapping jobs and explicit opt-in

When two sessions overlap, both job manifests can include the same
account debit. For example, two workers might report 1.07 and 1.01 CU
while the balance across their combined interval fell by 1.21 CU.
Use the balance log for an account forecast. Use the higher rate for
routing and keep the separate daily guard. The JSON field
`account_days_to_floor` holds today's reserve fixed and assumes no
refills or expirations. A reading older than one hour or a flat balance above
the reserve gives no forecast. The assumed refill date remains a guess
until the account records a refill or a day is configured.

An explicit `--colab-ok` or `HEAVY_SLOT_COLAB_OK=1` now also runs normal
command and source eligibility checks when automatic routing is enabled.
Passing those checks makes the job eligible for the spare-session and
size rules. Explicit permission alone never enables those rules.
For a routing check in a Lean checkout, run
`offload-target --dry-run --json --colab-ok -- lake build MODULE`.
Check `auto_eligible`, `target` and `triggers`. This submits no build.

### Unattended browser policy

The Python Colab CLI is launched with its own interpreter and browser opening
disabled inside the child for both captured and streaming execution. A failing
BROWSER command alone can fall through to the system default. A Drive consent
request remains an explicit failure and does not grant access or open a tab.
