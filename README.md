# Fleet

The working setup of one person learning and building in something as complex as medicine, made so that someone else can copy it: several Macs and AI coding agents that share the machines without fighting over heat, slots or quota; guards and tripwires so agents can work without prompts; data placed once and backed up off-site once; a morning check that says what broke; and the media players and algorithmic feeds, learning apps and instruments that run on top. The feeds are yours: they rank your own library, learn from what you play, skip and finish, and run on your own machines. [docs/stack.md](docs/stack.md) maps every layer and how far each has got.

In effect it is a recipe for a free, AI-first operating system. It runs on macOS today; nothing in the design needs macOS, and the platform-specific parts (launchd, FSEvents, cloud placeholders) are kept small.

Host names, drive layouts and limits live in `~/.config/<tool>/`, not in this repository.

**License:** MIT (see [LICENSE](LICENSE)).

## What ships here today

| Tool | Role |
| --- | --- |
| [heavy-slot](heavy-slot/README.md) | Machine-wide pool for heavy jobs (tests, builds). Cool/offload hooks optional. |
| [agent-mail](agent-mail/README.md) | Cross-Mac inbox for agent sessions; coordinator relay when a worker cannot SSH back. |
| [queue-steward](docs/queue-steward.md) | Orders heavy-slot waiters by score (live crate; wiring to your wait loop may still be manual). |
| [diskmap](diskmap/README.md) | Volume map, growth history, archive shipping; summary JSON for health UIs. |
| [placement](placement/README.md) | Data-set placement planner (`plan` / `apply` / `status`). |
| [agentkit](agentkit/README.md) | Canonical rules, guards, and provider sync (`sync`, `doctor`). |
| [utc-daily](bin/utc-daily), [utc-schedule](bin/utc-schedule) | Daily launchd jobs on a UTC schedule: launchd's calendar is local time in the zone the Mac booted in, so a laptop that travels fires jobs hours off. `utc-schedule` converts existing plists. |
| [git-stale-locks](bin/git-stale-locks) | Moves git lock files that no git process can still own (left by a restart or a killed agent) to the Trash, so the next agent is not blocked by `index.lock`. |
| [cowork](docs/cowork.md) | Work claims, leases, and board JSON for multi-agent coordination. |
| [tripwire](bin/tripwire) | Watches login keys, startup files, launchd jobs, listeners and accounts; pauses what changed, reversibly, and starts an agent to find out why ([docs](docs/tripwire.md)). |
| [idrive-ingest](bin/idrive-ingest) | Off-site backup of a Mac's drives and home through IDrive's Linux client in a small VM: one copy of each thing, daily, reported to the morning check, with a coverage audit so nothing misses the backup unnoticed ([docs](docs/idrive-ingest.md)). |
| [fleet-join](bin/fleet-join) | Makes a Mac one of the fleet, or says what it is missing: a recipe of check/apply steps (packages, repo, sync, tools, guards, one step per registered job), with steps that need a person named rather than attempted. Also the drift check for Macs already in ([example recipe](docs/examples/join.json)). |
| [fleet morning](docs/morning.md) | The daily check every layer reports into: disks and their trend, the age of each backup, failed launchd jobs, sync, agent capacity, and a check each project supplies (`.fleet/check`). One digest, one notification, findings filed as work items. |
| [colab-run](bin/colab-run), [offload-target](bin/offload-target) | Google Colab compute lane: eligible jobs route there on their own when the Mac is busy, hot, on battery or has a warm session spare; CPU-by-default runtimes, a warm pool so short jobs start in seconds, daily CU budget & balance floor, Drive checkpoint/resume ([docs](docs/colab-lane.md)). |
| [home-mirror](bin/home-mirror) | A laptop pushes its home to the hub once a day (unmetered, on mains, cloud placeholders never read), so it is backed up through the hub's pipe instead of a backup app on the laptop. |

Bash originals under `spec/` are the behavioural spec for heavy-slot and agent-mail while you validate Rust drop-ins.

**Not in this tree (yet):** `remote-run`, `ai-capacity`, and restoring a new Mac's data from its masters (joining it is [fleet-join](bin/fleet-join)). See [docs/architecture.md](docs/architecture.md) for the full layer map and gaps.

**Tested where:** every push runs `cargo test --workspace` on a GitHub macOS runner ([![ci](https://github.com/todd866/fleet/actions/workflows/ci.yml/badge.svg)](https://github.com/todd866/fleet/actions/workflows/ci.yml)), and the author's Macs run the same tests plus the Python tests of the private tree. Multi-machine behaviour is integration-tested with fixture hosts and fake SSH; treat first install on your own fleet as production validation.

## Five-minute quick start (two Macs, two tools)

Assumptions: macOS, Rust toolchain (`rustup`), SSH between a **coordinator** and at least one **worker**, and both machines can reach `~/.local/bin` on your PATH.

### 1. Build

```bash
git clone https://github.com/todd866/fleet.git
cd fleet
cargo install --path heavy-slot
cargo install --path agent-mail
```

### 2. heavy-slot on each Mac

```bash
heavy-slot status
heavy-slot -- true   # should exit 0 and log a line under ~/.local/state/heavy-slot/jobs.jsonl
```

Optional per machine: `~/.local/state/heavy-slot/limit` (one line, max slots) and `cool` (target °C when Glancebar is installed). Details: [heavy-slot/README.md](heavy-slot/README.md).

### 3. agent-mail identity and relay

On every Mac:

```bash
agent-mail install desk    # replace desk with this Mac's short name
```

Coordinator only (polls workers listed in `~/.config/agent-mail/hosts`):

```bash
# ~/.config/agent-mail/hosts — one SSH alias per line, e.g. lab
agent-mail relay
```

LaunchAgent template: [docs/launchd/com.example.agent-mail-relay.plist](docs/launchd/com.example.agent-mail-relay.plist).

Send a note from the worker when the coordinator is reachable:

```bash
agent-mail send desk:myproject "hello from the worker"
agent-mail unread --mark
```

Full command reference: [agent-mail/README.md](agent-mail/README.md).

### 4. Verify like a stranger

```bash
./scripts/smoke.sh
```

## Offload heavy jobs to Colab

Self-contained compute (Rust, Lean, Python, Node, Julia, R, `make`, and shell scripts run by
path) can run on Google Colab when your Mac is busy, hot or on battery, or when a warm session is
spare. You need a Colab plan with compute units. On a fresh Mac, one command per step:

```bash
# 1. Google's Colab CLI, and the account it uses
uv tool install google-colab-cli                 # as its README says
gcloud auth application-default login            # ADC: what `colab --auth adc` uses
colab --auth adc usage                           # prints the compute-unit balance

# 2. colab-run on your PATH (its first line names a Python 3.11+; else run `python3 bin/colab-run`)
ln -sf "$PWD/bin/colab-run" ~/.local/bin/colab-run

# 3. Fleet's Colab settings (copy, then set [budget] refill_day to your plan's)
mkdir -p ~/.config/fleet && cp docs/examples/colab.toml ~/.config/fleet/colab.toml

# 4. Ask whether a command may go, without starting anything
colab-run eligible -- lake build

# 5. Run jobs through the slot limiter: an eligible one routes to Colab on its own
heavy-slot -- lake build

# 6. Keep a warm session, so the next short job starts in seconds
colab-run pool up

# 7. What it costs and where it stands
colab-run pace
colab-run pool status
colab-run ps
```

Routing is on by default; `--colab-ok` is needed only with `[auto] enabled = false` in
`colab.toml`. **What stays on your Mac, and why.** Colab gets the job's own scope and nothing
else: a project's tracked files, or one job's state directory, minus secrets, and never a path
under an external volume, `~/Desktop`, `~/Documents`, `~/Library` or iCloud. A scope holding
health, patient, learner, student, financial or PII data, or a confidential manuscript, is
refused whole, by file name, tracked or not. Jobs that publish, push, reach a database or a
container, use a macOS-only tool, or run a script that does any of these stay local;
`colab-run eligible` says which rule. [docs/colab-lane.md](docs/colab-lane.md) has all of it.

## Configuration map

| Tool | Config directory |
| --- | --- |
| heavy-slot | `~/.local/state/heavy-slot/` (limits, mode, cool) |
| agent-mail | `~/.config/agent-mail/` (`name`, `hosts`) |
| diskmap | `~/.config/diskmap/config.json` |
| placement | `~/.config/fleet/placement.toml` (from `placement init`) |
| agentkit | `~/.config/agentkit/` (see [agentkit/example](agentkit/example/)) |
| cowork | `~/.config/cowork/config.json` |
| colab-run | `~/.config/fleet/colab.toml` (from [docs/examples/colab.toml](docs/examples/colab.toml)) |

SSH host aliases for relay and remote work: `~/.ssh/config` plus `~/.config/remote-run/hosts` when you add offload scripts. Walkthrough: [docs/setup.md](docs/setup.md).

## Documentation

| Doc | Contents |
| --- | --- |
| [docs/setup.md](docs/setup.md) | SSH, host lists, launchd templates, checklist |
| [docs/architecture.md](docs/architecture.md) | Scheduling, messaging, capacity, policy, monitoring |
| [docs/storage-policy.md](docs/storage-policy.md) | Data classes and placement overview |
| [docs/colab-lane.md](docs/colab-lane.md) | What may run on Colab, automatic routing, the warm pool, and what stays local |

## The rest of the setup

Fleet is the core. These projects run on the same machines, share the slots, drives and backup, and report into the same morning check. Install what you need.

| Project | Role |
| --- | --- |
| [Cohort](https://github.com/todd866/cohort) | Open-source spaced repetition for medicine, scheduled over an embedding of concepts. |
| [anki-harness](https://github.com/todd866/anki-harness) | Scripted scenarios run inside a real Anki, across released versions. |
| [Carousel](https://github.com/todd866/carousel), [DeckKit](https://github.com/todd866/DeckKit) | Teaching decks an agent can write and revise. |
| [Glancebar](https://github.com/todd866/glancebar) | Menu-bar vitals and fleet rows, and the music player: lossless hot set on the laptop, masters on the hub, cold tier in the cloud, a scout that finds and acquires new music, a daily new-music radio. heavy-slot's cool gate reads its thermal state. |
| [Onto the TV](https://github.com/todd866/onto-the-tv) | TV channels fed by your own videos: each learns from skips and completions, avoids repeats, keeps taste per viewer, and plays on the TV over the home network. |
| [Energybar](https://github.com/todd866/energybar), [Isobar](https://github.com/todd866/isobar) | Home energy and weather/aviation instruments in the same style. |

## Contributing

This repository is exported from a larger private tree: an allowlist chooses the files, and a leak check plus gitleaks must pass before each sync. Issues and pull requests are welcome; a change accepted here is applied to the private tree and comes back with the next sync. Keep site values (host names, volume names, home paths) in config, with generic examples in code.
