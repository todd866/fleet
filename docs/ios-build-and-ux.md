# Building and checking the iPhone apps

Use the app's existing build command and XcodeGen spec. The build helper owns simulator selection, scheduling and artifact paths. Keep platform-specific work such as a Rust keyboard core or Metal archive in the owning repo. Check the app's instructions for the current command.

## Device builds and distribution

Fleet's reference commands are `bin/fleet-ios test`, `bin/fleet-ios publish-ipa --no-upload` for a local export and `bin/fleet-ios install-device` for an authorised installation. Mission Control retains its own `bin/agy-control-ios test` and `build-device` commands. Keep signing and server overrides in the local configuration.

Retry provisioning with the same requested capabilities. A cached profile must satisfy those capabilities too. Check signatures on the archive and again after distribution export, since export can re-sign the product. An app that reads shared data through an extension needs the configured App Group on both signatures. To check an existing Fleet artifact from the Fleet checkout, run

    bin/ios-verify-app-group /path/to/Fleet.app --extension FleetWidgets.appex --group-info-key FleetAppGroup

This helper reads the runtime group from each target's Info.plist. For another app, supply its key and the extension names that use the group. A passing signature check establishes what the binaries contain. Device provisioning and a working app-to-extension data exchange have their own installation and functional checks.

Fleet serialises build operations per checkout and starts each device archive in a fresh directory. A validated archive and its dSYMs remain at `ios/build/Fleet.xcarchive`. Its `fleet-build.json` records the source revision, dirty flag, build number and checks. After a successful Apple export it also records the SHA-256 of `ios/build/Fleet.ipa`. A failed export leaves the previous IPA in place. Match its digest to the receipt before referring to it as this build. A dirty flag means local inputs also contributed and the commit alone cannot reproduce them.

Builds share the Mac (2 Dec 2026, owner: "make sure everybody's playing nice", after load 200 from twelve
parallel xcodebuilds). `xcodebuild` and `swift` on PATH are `bin/heavy-shim`: a build or test action joins
`heavy-slot` automatically, a nested call inside a slot or `remote-run` runs directly, and `-version`/`-list`
style calls never queue. Do not call `/usr/bin/xcodebuild` by absolute path to skip the queue; a long wait in
`heavy-slot status` means the Mac is busy, so offload (`offload-target`) or wait.

Keep the iOS simulator runtime that matches the installed Xcode. On 8 Nov 2026 iOS 27.0 was removed as superseded
by 27.1, but 27.1 supports only the iPhone Duo, so every other iPhone test was impossible until 27.3 was downloaded
on 30 Dec (64 device types). Before removing a runtime, count what the remaining one supports:
`xcrun simctl list runtimes -j` and read `supportedDeviceTypes`.

Never give `devicectl device copy to` the option `--remove-existing-content`. Its help speaks of the destination directory, but it
empties the app's whole data container: on 31 Dec 2026 it was meant to clear one test folder on the Apple TV and took every game's save
and an installed 8 GB game with it. Let the app clear its own files, and copy the saves off a device before writing to it in a new way.

## Phone UX acceptance

Pick the action someone opens this app to finish. Start from a realistic fixture, use the visible controls, and assert the specific result. For a reply, assert the expected thread and exactly one stored message. For a saved track, relaunch with the server unavailable and check the selected recording plays from the local file with silent audio QA. For typing, assert the expected text including spacing. Keep account changes, personal media and real outgoing messages out of these fixtures.

For an XCUITest journey, retain the run's xcresult and check the exact case. From the Fleet checkout run

    bin/ios-check-journey /path/to/run.xcresult 'Suite/testMethod()'

Inspect light and dark phone captures with the actual content. For input screens check the send or save action with the keyboard open. For dense shelves check a narrow viewport, enlarged text, missing artwork and similar long titles. Keep the full title reachable by touch and VoiceOver. Record the simulator model and OS with the result. Use the existing phone control tool for device-specific behavior such as installing a keyboard or starting hardware playback.

Report which revision was built, which journey passed, and where it ran. Record installation or distribution only when observed. Keep private captures and test bundles on the machine that ran the test.

## Architecture rules for apps (30 Nov 2026, from real failures)

Every native app (iOS, macOS, watchOS, tvOS) follows these. Each came from a shipped bug; an audit of two
study apps found 26 more of the same kinds.

1. **Assume the process dies at any moment.** iOS suspends a backgrounded app, kills it for memory, and the
   network drops. Long work (sync, download, import) saves progress after every step, does a bounded amount per
   run, resumes from the saved point, and is safe to run twice. A walk that saved its cursor only at the end
   restarted from page one on every sync and never finished.
2. **Something must start the work again.** Sync on launch, on returning to the foreground and on regaining the
   network, not only on first run or from a button the UI may hide. Wrap it in a background task on iOS.
3. **Record every outcome.** Success and failure, timestamped, stored where a copy of the device database shows
   it. No `try?` or empty `catch` on work the user depends on. Never say "queued" or "saved" unless it was.
4. **One at a time.** Any job that can be triggered twice (sync, import, download, flush) is single-flight.
   Queues persist across launches and an item leaves only after the other side acknowledges it.
5. **Bound memory and disk.** Never load a whole table or all media into memory. Big blobs go to files with a
   cap and eviction, not into the sync log. Heavy work stays off the main thread.
6. **Every network call has a timeout, backoff and a cancel path.** Tokens live in the Keychain, never in
   UserDefaults, SQLite or logs, and are sent only over TLS or to a paired, verified peer.
7. **The web page is the spec.** When an app mirrors a website, put a phone-size capture of the web page beside
   a render of the app before shipping, and match it element for element. Words on screen say what a number
   is, and learners see counts of cards, never estimated minutes.
8. **Verify on the owner's real device by the recorded outcome.** "The code is in the binary" or "a count moved
   once" is not proof. Run it, read the saved outcome, run it again and check it resumed.

## Storage: every app plays nice on the device (2 Dec 2026)

Owner, 2 Dec 2026: "Any app we build, it's gotta play nice on storage." That morning his 512 GB phone had
40 GB free. A games app held 140 GB in seven games, with its Free action hidden in each row's menu, no
record of when a game was last played, and no warning that a freed game could not come back while the hub was
down. A study app capped its study figures at a guessed 6 GB when the library measured 15 GB ("How did you pick a 6gb
cap?").

Any app that keeps more than a few hundred MB on a device follows these, on every platform:

1. **Limits come from a measurement.** Count times mean size, read from a real device, written beside the
   number in the code with the date. No guessed caps. Protect the device with a free-disk reserve (10 GB on a
   phone, 3 GB on a Mac) rather than a small ceiling, and count what is already stored on both sides of the
   limit, or a device holding more than its free space will download nothing.
2. **The app shows what it holds.** One place lists the stored items largest first, each with its size and
   when it was last used, and a visible control that frees it. A per-item menu is not that place.
3. **Last use is recorded.** When each large item was last opened is stored where a copy of the device's data
   shows it.
4. **Freeing never costs the person their own work.** Saves, progress, annotations and settings live apart
   from data that can be downloaded again, and a test proves freeing leaves them alone.
5. **The app says when it cannot come back.** Before deleting data that is downloaded from our own server,
   check the server is reachable. If it is not, ask first and say so.
6. **Data that can be downloaded again is kept out of device backups**, and its download resumes where it
   stopped (rule 1 of the architecture rules above).
7. **No test litter.** Screenshots, logs and temp files a QA run writes on a device are removed by that run,
   or capped.
8. **Read the real device.** `pymobiledevice3 apps list --udid UDID --type User --calculate-sizes` gives every
   app's size and `pymobiledevice3 lockdown get --udid UDID com.apple.disk_usage` the free space; both work
   over the cable without opening anything on the phone. Run them after any change to what an app stores and
   in the morning check, and report our apps' sizes beside the phone's free space.

State on the owner's iPhone, 2 Dec 2026: a games app 140.6 GB, a video app 26.5 GB, a study app 2.5 GB,
another study app 2.2 GB, a radio app 1.6 GB; everything else of ours under 1 GB. Done that day: the games
app, rules 2, 3 and 5; the study app, rule 1. Not yet checked against this list: the video app, the radio
app, the other study app, and the first study app for rules 2 to 5.

## Ship gate: no app reaches a device without its icon and name (30 Nov 2026)

Owner, 30 Nov 2026: "every time you make an app you do the laziest possible thing and launch with no icon".
Install on the owner's devices with `ship-app DEVICE_ID Built.app` (fleet/bin, on PATH), never a raw
`devicectl device install app`. It refuses an app (or embedded watch app) whose Info.plist names no icon, whose
icon is not compiled in, or whose home-screen name is a raw target name like "OntoTheRadioTV". `ship-app --check`
runs it without installing. Every new target, from its first commit, has:

- **iOS / watchOS:** an `AppIcon` set with the 1024 master (watch included; a phone app with an icon-less watch app
  fails).
- **tvOS:** the layered "App Icon & Top Shelf Image" brand assets, not an AppIcon set. Generate them from the app's
  1024 icon with `tvos-brand-icon SOURCE_1024.png TARGET/Assets.xcassets "App Name"` and set
  `ASSETCATALOG_COMPILER_APPICON_NAME: "App Icon & Top Shelf Image"`.
- **macOS:** an `AppIcon` set with the mac sizes.
- **A human display name** (`CFBundleDisplayName`), and a top-shelf or widget image where the platform shows one.

A new app with no icon yet gets one drawn before its first install (a crafted placeholder in the app's palette
counts; a blank or system default does not).

## A new platform is a port of the reference, never a fresh design (30 Nov 2026)

Owner, 30 Nov 2026: "every time I fine-tune a ux into something reasonable it never translates... all these tvOS
apps we've built are pretty shit, the UX is wildly different from the version I got right. None of this should be
hard, just start with UX patterns from established apps and go from there." When an app goes to another platform
(tvOS, watchOS, macOS, web), the brief names the **reference**: the owner-tuned version of that app (its code, its
decision docs, its renders), or, where none exists for that kind of screen, an established app (Apple TV app,
Netflix, Apple Music, Infuse). Copying established layouts and interaction patterns exactly is expected. The work
starts by rendering the reference into `docs/ux/reference/`, then ports screen by screen with side-by-side renders
in `docs/ux/side-by-side/`; every deviation is forced by the platform and listed with its reason in
`docs/native-parity.md`. "Design a TV app" is not an acceptable brief.

## Standard development pattern: spec in Rust, rules proved in Lean (1 Dec 2026)

Owner, 1 Dec 2026, on defining UX in Lean/Rust: "yeah I think it's gotta be our standard software development
pattern." For every app (web, iOS, macOS, watchOS, tvOS) and every new feature:

1. **The spec is Rust.** A typed, executable definition of the behaviour (screens/elements and their sizes per window,
   visible strings and forbidden patterns, keyboard map, the interaction state machine, data contracts, plus shared transformation cores like `crates/constraint-core`) lives in **`~/Projects/constraint`** (with `.public-exclude` keeping app-specific layers separate from the public-safe Constraint core).
2. **The rules are proved in Lean.** Lean definitions are generated from the Rust model; theorems prove the invariants
   (every state reachable, no dead ends, Esc pops one layer, no key conflicts, actions always advance, no forbidden
   strings, plus morphism/appearance/projection/PHI-gate laws in `Constraint/` and `WebAlgebra.lean`). `lake build` with no `sorry` or `native_decide` is part of the gate (`~/Projects/constraint/scripts/check-all.sh`).
3. **Every platform is tested against the same spec.** Web Playwright tests and native real-window harnesses read
   `spec.json`; side-by-side comparisons use its element ids.
4. **Change order:** edit the Rust spec → regenerate Lean → proofs pass → each platform's tests pass → ship. Code that
   contradicts the spec is a bug in the code; a desired change starts in the spec, with the owner's reason recorded
   in its decision record.
Toolchains on the Macs: `~/.cargo/bin` (Rust), `~/.elan/bin` (Lean, as in ~/Projects/highdimensional); they are not on
the default agent PATH, so add them in scripts.

## UX scaffolding every app carries (30 Nov 2026)

Owner, 30 Nov 2026: screens get "manually painstakingly" tuned, then "another agent's gonna just come along and
fuck it up unless there's a background scaffolding that really explains what good UX is, why it's that way".
Every app repo has these four, and an agent reads them before changing any screen:

1. **Journeys** (`docs/ux/journeys.md`): the five to ten things a person opens the app to do (open a book and
   keep reading where they left off; review today's cards), each with its start state, steps, the exact outcome
   and the maximum taps or keys. Each journey has an executable test (XCUITest, or Playwright for web) run with
   real-shaped data, and the morning check runs them on the owner's real devices. A journey with no test is listed
   as untested, never assumed to work.
2. **Decision records** (`docs/ux/decisions/<element>.md`): what each element does, why (owner quote with date,
   commit SHA or rule file; no reason without a source), what was tried before and why it was rejected, its
   invariants, and the test that enforces each one (or UNENFORCED). `docs/ux/ownership.json` maps source files to
   records. A change to a guarded file updates its record or states "ux-ledger: unchanged-intent" in the commit.
3. **Reference renders**: every screen and state rendered headless at phone (390x844) and desktop (1440x900),
   light and dark, kept under `docs/ux/renders/`, and compared before a change ships. When the app mirrors a
   website, the web capture sits beside each render.
4. **Executable rules**: the architecture lint (rules 1–8 above) and the efficiency checks a script can make
   (tap counts per journey, nothing learner-visible that the decision records forbid).

Good UX here means the house rules in `~/.claude/skills/instrument-ux/SKILL.md`: open straight into the task,
show state at a glance, say what a number is, standard controls, keyboard-first on desktop, one screen with no
page scrolling, nothing added that was not asked for.

## Signing without the owner's Xcode login (29 Nov 2026)

The owner does not use the Xcode app and must not be asked to sign in to it. Build with `xcodebuild-asc` (in
`~/.local/bin`): it is `xcodebuild` plus the App Store Connect API key (`~/.appstoreconnect/keys/`, Admin,
issuer in `~/.appstoreconnect/issuer-id`; API access enabled 29 Nov). Profiles last a year, so ordinary
builds need no Apple contact at all; only a new App ID or capability does. Keep the Xcode app closed:
both sign-outs logged on 29 Nov (`~/.local/state/xcode-account-watch/changes.log`) began within seconds of
a command-line build starting while the app was open. Apple reserves bundle ids ending `.complication`;
use `.widget`.
