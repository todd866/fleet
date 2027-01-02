# idrive-ingest

Off-site backup of a Mac's external drives and home folder to IDrive, through IDrive's headless
Linux client running in a small Lima VM on that Mac. Use it on the Mac that holds your drives.

Why not IDrive's macOS app: it cannot select external volumes from its web console, and on a Mac
with spinning drives it read one disk for hours and stalled every other job on it. The Linux
client backs up any path it is given and runs where it cannot touch the host.

## How it works

- A Lima VM (Apple virtualization, virtiofs) mounts `/Volumes` and your home **read-only**.
- A container in the VM holds the client. Each source in the config is mounted read-only at
  `/backup/<name>`; the client's backup set is the single line `/backup`. Restores come back
  under the same names.
- **One copy of each thing.** Folders that are second copies are blanked inside the container
  with an empty tmpfs: a disk image whose mounted volume is also a source, a mirror of another
  source, caches, the VM's own disk, cloud-synced folders that would download on read.
- A source can wait: `after` a file exists (a migration's done stamp) or while a process runs
  (`wait_for`), so the backup never competes with a migration for a disk.
- `idrive-ingest tick` runs every 30 minutes from launchd: it starts the VM and container if
  they are down, starts a backup when none has succeeded in 24 hours or the sources changed,
  never runs two at once, and writes `~/.local/state/idrive-ingest/status.json`. A source marked
  `priority` that becomes available ends the running backup so the next run includes it.
- The client's login and history live in a Docker volume in the VM; the tick saves a copy to
  `login-backup.tar` (mode 600) once a day. New copies use gzip at the same path.
  The tick checks the compressed stream and tar contents before replacing a good copy.
  Use `tar -xf login-backup.tar` in a private empty directory for either format.
  For a tool requiring uncompressed input, decompress a gzip copy before piping it.
  This archive contains credentials. Keep it private and only restore with the original client stopped.
- The fleet morning check reads `status.json` as `backup:<host>:idrive-ingest`: green while the
  last good run is under a day and a half old, amber during a first seed, red when the tick
  stops, the VM is down, or no run has succeeded for three days.

## Setup

1. `brew install lima docker`. Create the VM (once):
   `limactl create --name=idrive-ingest --tty=false --vm-type=vz --mount-type=virtiofs --cpus=2 --memory=3 --disk=40 --mount-only=/Volumes,$HOME --network=vzNAT template:docker`
   then `limactl start --tty=false idrive-ingest`. Start it from a terminal or ssh session, not
   from launchd, the first time: macOS may ask for access to removable volumes.
   Then let the VM send with BBR (it stays set across restarts):
   `limactl shell idrive-ingest -- sudo sh -c 'echo tcp_bbr > /etc/modules-load.d/bbr.conf; echo net.ipv4.tcp_congestion_control=bbr > /etc/sysctl.d/90-bbr.conf; sysctl --system'`
   (see Sizing for why both are needed).
2. Write `~/.config/fleet/idrive-ingest.json` (format at the top of `bin/idrive-ingest`).
   `idrive-ingest plan` prints what would be backed up and what is blanked.
3. `idrive-ingest build` fetches IDrive's installer and builds the image in the VM.
4. Run the tick once (`idrive-ingest tick`) to create the container, then sign in:
   `idrive-ingest login` (email, password, two-factor code; set the backup set to `/backup`).
   You type the password, not an agent. A new device can refuse backups for up to an hour after
   it is first registered ("prepare header" timeouts); wait, do not re-diagnose.
5. Load [launchd/com.example.idrive-ingest.plist](launchd/com.example.idrive-ingest.plist)
   (replace REPLACE_HOME with your home folder) and watch `idrive-ingest status`.

Never start a second container with the same login: two clients on one IDrive device collide.
Never run IDrive's Archive Cleanup on a device that backs up drives you also offload to: it
deletes from the backup whatever is no longer at the source.

## Sizing

The client uploads at the line's full rate (63 Mbit/s here, about 0.65 TB a day). A first seed
of a few terabytes takes about a week; the morning check stays amber until it finishes.

**The route decides the speed (31 Dec 2026).** The client sends over one connection to a server 250 ms away. A single lost
packet makes the usual congestion control (cubic) slow down, and at that distance it takes minutes to recover: 5 to 7 Mbit/s of
the 30 allowed, whatever else the line was doing. BBR does not take loss for a full line: ten readings of 40 s gave 12 to 24,
19 on average. It has to be the VM's own connection for that. On the VM's default network the connections end on the host, which
sends with cubic, so the VM needs its own way out (`vzNAT`, interface `lima0`). The `bandwidth` limit is set on whichever
interface has the route out. To see it: `ip route get 1.1.1.1`, then `ss -tin` must name `bbr` for the connection to the server.

The client looks its server's name up for every batch, and a lookup that fails costs that batch (1,000 files, "failed" in the
count although most are on the server already), so the run gets no receipt. The container is therefore told to keep asking for
about 200 s (`--dns-option`). Failures come in spells when the hub is overloaded, as on 24 Nov 2026 and 1 Jan 2027: count them
with `grep -ac getaddrinfo` in the client's `.trace/traceLog.txt`, and look for "Clock change detected" in the VM's
`journalctl -u systemd-resolved`: many of those mean the VM was starved of processor time.

The limits of all uploads together may be more than the line carries. `bw-governor check` (every 5 minutes) lowers them all
in proportion when a ping gets slow and raises them again in small steps; a tick sets the VM's limit by the same level.

## Laptops

A laptop does not run a backup client. [home-mirror](../bin/home-mirror) pushes its home to a
folder on the hub once a day, when it is on an unmetered link and on mains power, under the hub's
disk slot. A home holds keys and personal files, so on a removable drive the copy lives inside an
encrypted disk image that the hub attaches before each pass (`home-mirror hub-attach`, which
creates it on first use); the image's volume is a source, the image file itself is masked, and
the copy goes off-site with everything else. Every
exclude in `~/.config/fleet/home-mirror.json` carries a reason, cloud placeholders are never read
(reading one makes the cloud download it), and replaced files are kept beside the copy.

Each run is two passes, each with its own space check and its own record.

| Pass | What it copies | Space it needs | Record in `status.json` | Morning row |
|---|---|---|---|---|
| Personal, first | The `class = "personal-unique"` data sets in `~/.config/fleet/placement.toml` whose paths exist under this home, one data set at a time | Per data set: its own measured plan, 10 % headroom and `min_free_gb`, against what is free at that moment; never `first_pass_free_gb` | `personal`, one entry per data set in `personal.sets` | `backup:<laptop>:home-mirror-personal` |
| Full | The whole home | As before: `first_pass_free_gb` for a first seed, or the measured plan with `preflight_space` | the top-level fields | `backup:<laptop>:home-mirror` |

The personal pass exists so that what cannot be replaced reaches the hub while the whole home
does not fit: a full pass that is waiting for space never skips, delays or fails it. Its list is
read from placement.toml on every run, so a newly declared personal data set is covered with no
change to home-mirror. A path that is not on this Mac, or that `home-mirror.json` excludes, is
named in `personal.skipped` with the reason.

A set that reaches two clouds without the hub does not need the hub's slow drive as well. `leave_out` in
`home-mirror.json` names it with the reason. Neither pass copies it, what the hub already has of it stays, and no row
claims a copy of it there. Never use `exclude` for this: `gdrive-backup` reads those lines too and would stop sending the
set to the very cloud that makes it safe to leave out. On 1 Jan 2027 three Photos
libraries of the same iCloud account, and the hub's own projects and agent files, had kept that drive busy for nine
days without one of them finishing: small files by the hundred thousand, and a database of 3 GB that Photos changes
every day and the drive writes at 0.4 MB/s. Check both clouds first: IDrive's own count of the folder
(`idrive-ingest/server-shows.py`) and the receipts of `gdrive-backup`.

The data sets are taken in the order placement.toml declares them, which is the order of
importance. An optional integer `priority` on a data set moves it: lower goes first, a data set
without one counts as 0, and equal numbers keep the file's order. Each set is planned alone and
copied when its plan fits; free space is read again after every copy. A set that does not fit is
recorded as waiting, with the room it needs, and the sets after it still go: one large set never
holds back the small ones. A set's waiting answer is kept for `preflight_cache_h` (6 hours) so
it is not planned again to learn the same thing; that never puts off another set.

Every copy waits its turn for the hub's disk, which can take hours, however little it has to send.
So the small sets that are due go together, as one copy in one turn: the first due set that is
small, and the small ones after it, up to 15 minutes at `bwlimit_kib`, 2 GB and 20,000 files in
all, measured on the laptop. rsync gives one answer for all of them, so a failure or a stop
credits none; after a failure each goes alone until it has gone through, so one unreadable file
cannot hold back the rest. A set with nothing to send still goes to the hub: on a laptop whose
files are cloud placeholders "nothing" is not proof of a copy. `personal.last_batch` names the
sets, the outcome and what was sent. Placement gets a row only for a set that held bytes, with
that set's own size.

Each set copies into the same tree the full pass uses, at the same paths, so the full pass sends
none of it again; the excludes and the placeholder rule apply unchanged. Like the full pass a set
gives up the hub's disk slot after `slice_s`. That ends the personal pass for the run and the
full pass does not start; the next run skips the sets already copied in this cycle and resumes at
that set. A copy stopped because the laptop came into use, lost mains or went onto a metered link
is `deferred`, in either pass, not a failure. A Mac with no placement.toml has no personal pass
and no personal row.

`personal` in `status.json` holds, for each set, `name`, `paths`, `state` (`ok`, `waiting for
space: …`, `slice used, continues`, `deferred: …`, `queued: …`, `skipped: …` or `failed: …`),
`planned_bytes`, `required_free_gb` and `last_success_epoch`; and for the pass `sets_total`,
`sets_copied`, `sets_waiting`, `copied_paths`, and a `last_success_epoch` that is the oldest
set's and is present only when every set has been copied.

The full row is amber after two days without a good copy and red after a week. The personal row
is judged set by set:

| Personal row | When | Shows |
|---|---|---|
| Green | Every set has a good copy less than two days old | the age of the oldest set's copy |
| Amber | A set is waiting for space (however long), has never been copied, was stopped part-way, or its copy is two days old | `9 of 14 sets`, and in the detail each waiting set with the free space it needs and the size it has to copy |
| Red | A set failed and has no copy at all, or a set's last copy is a week old | the set and its state |

Neither row colours the other: the personal row is green with every set copied while the full
row stays amber with "waiting for space". A laptop whose home-mirror predates the personal pass
shows the personal row amber until that pass has run.

To see what the personal pass would do without copying anything, run
`home-mirror run --dry-run --personal` on the laptop. It plans every set (an rsync dry run each,
under the hub's disk slot), counts each set that fits against the ones after it, prints the
result and writes neither `status.json` nor the replica rows.

## Telling placement what is held

`status.json` keeps `held`: for each source, when the newest successful run that included it
finished. After each good pass home-mirror writes `~/.local/state/placement/replicas.d/home-mirror.json`
on the laptop: one row per top-level home folder (encrypted when the copy sits in an encrypted
image, with the folder's excludes listed as `except`), and a second, off-site row once `held`
for its source (`offsite.source` in its config) is later than its first pass. `placement status`
reads every file in `replicas.d/` beside `replicas.json`, so its copy and off-site checks report
what really exists.

A copied personal data set counts the same way before any full pass has finished: one row per
path of a set that has been copied (`personal.copied_paths`), so a personal data set has its
encrypted second copy as soon as its own copy succeeds, and a set still waiting has none. It is
off-site only once the hub's backup has started and finished a run after that set's copy; until
then there is no off-site row. A path is never given two rows for one copy (placement counts rows
as copies): where a full-pass row for the top-level folder exists it is the only row, and its
off-site row then waits for a backup run later than the newest copy under that folder. A copied
path that lies inside a set still to be copied earns no row until that set is copied: placement
would read the smaller copy as a copy of the whole set.

## Coverage: nothing misses the backup unnoticed

Every 6 hours the tick lists the volumes the VM can see. Each must be a source, inside one, or a
key of `not_sources` with a reason; every mask on a source needs a `why`. After each successful
run it counts the files under `/backup` and compares them with the files the client considered.
An unplaced volume, a missing source, a mask without a reason or a gap over 0.5 % turns the
morning row amber. The VM does the listing because it can read every drive: on macOS a
background job may not be allowed to open removable volumes.

### A home as a source: folders the VM may not read

macOS charges the VM's file access to `limactl`. Without Full Disk Access that program gets
"Operation not permitted" for `Library/Messages`, `Library/Mail` and the like, and for Desktop,
Documents and Downloads it may raise a question on the screen, with every read of the VM waiting for
the answer. A run over a whole home would then end without a result, or not end. Full Disk Access for
`limactl` would open the same folders to every other VM on that Mac, so name them instead:

```json
{"name": "home", "path": "~",
 "not_in_idrive": [{"path": "Library", "why": "macOS keeps parts of it from the VM; held by the second cloud"},
                   {"path": "Documents", "why": "the same"}]}
```

The source is then mounted folder by folder, under the same names in the cloud. The folders named here, and
top-level folders in `mask`, are neither mounted nor looked at (a mask alone does not help: docker opens
the folder to blank it). They stand in `source_paths` as masks, with the mounted ones in `folders`, and
`proof.py` takes nothing outside `folders` for held. Files that lie loose at the top of the home are not
sent either. The key is separate from `mask` because `gdrive-backup` takes this file's masks as its own:
what is named here must have its copy there. Only top-level folders can be named. A folder whose name docker
cannot take in a mount (a comma, a quote, a control character) is left out too, and the morning row names it.

## Resuming laptop copies safely

`home-mirror` can check `hub_mount` before `hub_prepare`, avoiding a disk-slot wait when the
existing encrypted destination is already mounted. Set `preflight_space: true` to measure the
remaining rsync transfer instead of requiring the original first-seed capacity after a partial
copy. The receiver rechecks that requirement inside its disk slot; the reserve is never waived.
`bwlimit_kib` can limit transfer pressure while cloud ingest runs. Each host has one run lock.
A failed cloud-placeholder scan aborts the copy. Off-site replica claims require a backup run
started after the latest completed home copy; an older seed is not proof of newer files.
The personal pass always measures each set's transfer, whatever `preflight_space` says, and keeps
a plan log and a copy log per set in `~/.local/state/home-mirror/personal/`, a folder home-mirror
itself leaves out of the copy. placement.toml is TOML,
which needs Python 3.11: under macOS's own older `python3` home-mirror has a Homebrew `python3`
read it, and when none can, the personal record says `failed`, never a copy.

The existing mounted home source can hold separate host folders without restarting the IDrive
container. Files added after its initial scan require a later successful ingest before they
count as off-site. Do not change source mounts or restart the running first seed just to add them.

New home-copy attempts may set `hub_priority_lock` to the hub archive batch's existing lock.
A held lock (or an unavailable check) defers the new attempt; an already-running copy is not
interrupted. With `preflight_space`, an impossible plan is reused only to defer for up to
`preflight_cache_h` (default 6 hours). More destination space triggers a fresh plan; `--force`
requests a fresh plan after substantial source reduction. A cached plan never authorizes a
copy. This avoids repeatedly scanning millions of files while the missing archive copies wait.

## Priority batches before bulk

Optional `priority_batches` entries contain `name`, absolute host `paths`, and `every_h`
(default 24). For example, a batch `laptop-offloads` can select `/Volumes/Archive/laptop`.
`preempt_bulk_for_priority: true` permits a graceful stop of a bulk run when a priority
batch is due. No cloud files are deleted. The same persistent client login/history volumes
are retained; narrow read-only mounts preserve `/backup/<original-source>/<relative-path>`.
The configured backup set stays `/backup`. Sources outside the batch return for the bulk run.

`bulk_leaves_free: 0.1` lets the general run rest while less than that share of the IDrive plan is
free, so that the priority scopes keep room. It is off unless set. Do not set it where the general
run is the only backup of a home.

`ledger_copy: "~/.local/state/idrive-ledger"` leaves a copy of the ledger (`cycle.json`) and the requests there at the
end of each check. The state folder itself is masked from every backup, since a copy of the client's login lies in it, so
without this the record of what the server has confirmed is on one disk only.

`follow_runs_h: 4` lets one check stay with the runs for up to so many hours. A check starts one run, so
with a check every 30 minutes a queue of small requests is mostly waiting: six runs with under five
minutes of work took 2 h 21 min on 29 Dec 2026. With the setting, the check waits for the run that is
going. When that ends, it is judged as always (result, file count, receipt) and the next scope starts at
once, 23 seconds later the first time. During a long run it looks again every half hour, for a run that
has stalled and for the speed of the line. launchd counts the job's interval from the end of the job, so
a number shorter than the runs only moves the gap. A check that has a problem to report, finds no run, or
finds the general run, ends as before. It is off unless set; leave it off where a schedule has to stop
the client at a fixed time, because the check holds `run.lock` while it waits.

Before every run the client asks the server how much room is left, and it sets no limit for the answer. On
31 Dec 2026 the answer broke off and the run stood for ten minutes with nothing on the line. A check ends
such a question after two minutes, and the client goes on without it.

`slow_drives: ["/Volumes/Archive"]` names drives whose folders and batches wait until every whole source
elsewhere (a home on the Mac's own disk) has had one finished run. There is one client, and a scan of
small files on a slow, busy disk occupies it for hours while almost nothing is sent: on 31 Dec 2026 it
went through 55 files a minute, with 214,000 to go in two folders, ahead of a home that had never had a
run. A home that was given up holds nobody back, and a run in progress is left alone. Without the
setting nothing waits.

After a run over a whole source, `idrive-ingest/compare-index.py` looks up each file on disk in the
client's own index and says why any is not held: newer than the run, gone, sent according to the
run's log (the index keeps nearly every changed file as not held), or older (missed). A
drive that is in use changes during a run of many hours, so its totals never match exactly; such a
run is recorded under `passes`, which lets the queue move on. It is not a receipt and never allows
a delete. Files that came since the run began do not count against it, however many. With more than
200,000 files missed there is no pass, and the note names the folders that lack most.

A finished run counts for others only when IDrive's own server confirms it. The client's log and index say "sent"
as soon as an upload was taken, and the index drops a scope when the next one starts. `idrive-ingest/server-shows.py`
asks the server, read-only and with the client's own login:

- about twelve of the files each run sent, spread over it, the last among them, and the twelve largest: the server
  must have each with the size in the log, and a new file must have come during that run, or be the file that is on
  the drive now, to the byte and the second (a name that was there before keeps the date it was first stored). Every
  receipt and every pass needs this. The answer is right within seconds of an upload. When the server lacks one, it is a problem a
  day after it first said so, and `proof.py` refuses everything. When it cannot be asked (the VM is off outside its
  window), that is a note. Inside its window a VM that is off because nothing is due is started for the question.
- how many files and bytes it lists in each folder of a receipt: just as many files as the run says it holds, and just
  as many bytes as the client's index has for them. A SUCCESS line in the log proves nothing: on 2 Dec 2026 it
  stood for a video of 448 MB of which the server had the name and 0 bytes, in a run of 513,033 files. One question
  of two seconds, exact for a folder of any size. This list can be days behind: on 1 Jan 2027 it lacked 790,000
  files, while files asked for by path came back identical. It also keeps what was deleted here since an earlier run,
  so more files than the run had prove nothing either: until 2 Jan 2027 they did, and five receipts had counted that
  way. Nor does it show that a file was changed without a change of size: when one of a receipt's files was ever sent
  twice, by the client's own logs, the list is no proof and the comparison below decides. The index knows a run's files until the next one starts, so it is asked at once after a run. A
  receipt whose size was not noted then does not count, and the note says to request the scope again. Files that
  IDrive refuses and `accept_failed` names are left out of both sides.
- instead of that list, for a scope without masks: what is on the drive now, folder by folder. A folder of which the server
  lists just the files and bytes on the drive is done, unless a file in it was ever sent twice; any other is opened. Its own files must be in its list with the
  same size and time, or there when asked for by path, and its subfolders are compared in the same way. A list that cannot be read in full
  is no answer, as it is what says that a file is in the server's bin. The scope must
  still have as many files as the run; when it does not, a note says to request it again. Its bytes are compared with the
  drive and not with the run's: the client's index has some files with 0 bytes. This takes ten minutes of each
  question, the smallest scope first, and the next one goes on where the last stopped (`turns` in the receipt), as long as
  no name, size or time changed. A scope that fails, or that has more than 40,000 files, is compared again after six hours.

Until then the scope stays in `cycle.json`, where the queue sees that it is done, and out of `status.json`: no
receipt, no pass, nothing `held`. The server is asked again every 20 minutes. Read `status.json`, never
`cycle.json`, to learn what IDrive holds. In the ledger, `server.seen` is the time up to which the sample was
confirmed, and `listed` and `bytes` in a receipt are the server's count and the index's size. To get back a file
that no listing shows, name its path in the list given to the client's `--files-from`.

A completed, zero-failure batch receives its own path-bound receipt in `cycle.json` and
`status.json`; it does not qualify as a complete backup of all drives. A freshly verified
offload sends `idrive-ingest request PATH VERIFIED_AT`. This makes its priority batch due
again if the previous run began before verification, even if that run finished recently.
The offload queue verifies the source and destination again after qualifying cloud coverage.
A later bulk run does not erase a valid narrow receipt. Changed masks, paths, missing sources,
failed files, and stale observations still prevent reclamation.

A batch or request over a whole source takes a day or more, so it waits for the smaller ones (unless its last run took
less than two hours). Among several that are due,
the one whose last run began longest ago goes first, whether or not that run counted.

Verified requests run oldest first. `request_order` (a list of host path prefixes) puts matching
requests ahead of that, for example a folder that is the only copy of a machine before folders still
held elsewhere. A priority run that ends without a receipt is retried: a configured batch or a folder
in `request_order` at its place, any other requested folder after those not tried yet. After three
such runs the scope is set aside for 24 hours with a problem naming the failed files, so it cannot
block the queue. A new verification request brings it back at once.

IDrive reports a run with some failed files as `Success*`. It counts as a success only when the log
names every failed file and each matches a regular expression in `accept_failed` (for example
`/Library/Containers/com\.apple\.news/Data/Library/Caches/` for cache names too long to store, or
`/Icon\r$` for Finder's custom-icon files). The receipt then lists those files as
`accepted_failures`. With no `accept_failed`, a `Success*` run is never a success.

A run that considered more than 30% fewer files than the one before it earns no credit: a source has usually gone
missing. `may_shrink` names the folders (exactly, no patterns) where a drop is normal, such as the originals in a Photos
library that macOS clears once iCloud has them; there a run is credited when it considered every file on disk.

One lock serializes ticks; phase state is persisted before changing mounts so restart resumes
the same plan. Priority runs complete before bulk resumes. Existing uploaded paths remain in
the account, and completed files are available to the client's incremental backup logic.
Archive Cleanup is never part of this cycle.

## Known limits

- **Host mount replacement stales the VM's view (4 Dec 2026).** The lima VM exports the host's
  `/Volumes` read-only over virtiofs. Any host-side mount replacement under `/Volumes` while the
  VM is up — drive replug, image re-attach, array move — leaves the VM serving the dead pre-change
  mount trees: scans on the replaced volumes report considered 0 / present 0 and the run ends
  `Failure` with 0 failed (seen after a re-enumeration remounted one volume and a second volume was
  re-attached underneath a VM booted before both). Fix: `limactl stop/start idrive-ingest`. The
  tick's cadence and retry ledger keep the affected scope's place; a run killed by the restart
  keeps its place too (receipt-less ends are retried, and after three the scope rests 24 h).
  Before stopping the VM, check `last_start.at` and `running` in `status.json` against the clock
  so a run started seconds earlier is not killed ~2 min in. Verify: the next run on a
  replaced-volume scope reports considered > 0 (the `idrive-share-watch-*` watcher pattern in
  `~/.local/state/agent-tick/` mails this verdict).
