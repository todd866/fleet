#!/opt/homebrew/opt/python@3.15/bin/python3.15
"""home-mirror: what is skipped, when a pass is skipped, and the rsync it runs.

Breaks this guards against: a cloud placeholder read (iCloud downloads it), an exclude that
matches the wrong file, a pass over a metered link or on battery, a copy that loses deleted
files instead of keeping them, or a copy that runs outside the hub's disk slot. The personal pass:
personal data left uncopied because the whole home does not fit, a personal copy that skips its
own space check or never yields the disk, a list of personal paths kept anywhere but
placement.toml, or a copy counted twice, or as off-site before the hub's backup has run.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load():
    loader = importlib.machinery.SourceFileLoader("home_mirror", str(ROOT / "bin/home-mirror"))
    spec = importlib.util.spec_from_loader("home_mirror", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


M = load()
# No test reads this Mac's own home: the personal pass looks for <HOME>/.config/fleet/placement.toml.
M.HOME = Path("/nonexistent/home-mirror-tests")
# placement.toml is TOML: under a python3 older than 3.11, home-mirror borrows a newer one.
READS_TOML = sys.version_info >= (3, 11) or any(os.path.exists(p) for p in M.PYTHONS)
CFG = {"hub": "hub", "dest": "/Volumes/D/laptop-home", "every_h": 20, "min_free_gb": 40,
       "require_ac": True, "exclude": ["/Library/Caches/"], "skip_dataless": ["Desktop"]}


class Patterns(unittest.TestCase):
    def test_a_placeholder_path_is_anchored_and_its_wildcards_escaped(self):
        self.assertEqual(M.rsync_pattern("Desktop/a [1]*?.pdf"), "/Desktop/a \\[1\\]\\*\\?.pdf")

    def test_dataless_lists_only_files_under_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "Desktop").mkdir()
            out = SimpleNamespace(stdout=f"{home}/Desktop/x.pdf\n/elsewhere/y\n")
            self.assertEqual(M.dataless(home, ["Desktop", "Absent"], run=lambda *a, **k: out), ["Desktop/x.pdf"])


class Rsync(unittest.TestCase):
    def test_deletions_are_kept_and_the_hub_side_holds_a_disk_slot(self):
        args = M.rsync_args(CFG, Path("/tmp/ex"), "20261115T000000Z")
        self.assertIn("--backup-dir=/Volumes/D/laptop-home-versions/20261115T000000Z", args)
        self.assertIn("--delete", args)
        remote = args[args.index("--rsync-path") + 1]
        self.assertIn("disk-slot --label home-mirror", remote)
        self.assertIn("'/Volumes/D'", remote)
        self.assertEqual(args[-1], "hub:/Volumes/D/laptop-home/")

    @unittest.skipUnless(os.path.isfile(M.RSYNC), "requires modern rsync")
    def test_transient_cache_is_hidden_and_receiver_protected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = root / "source", root / "mirror"
            ci = ".local/state/demo-local-ci/runs/demo-local-ci-example/tmp"
            for rel in [".agent-bin", ci + "/agent-files-test", "Projects/demo/.worktrees/worker/p/.lake.seeding",
                        "Projects/demo/.worktrees/worker/.next/cache"]:
                for directory in (src, dst):
                    (directory / rel).mkdir(parents=True)
                (src / rel / "new").write_text("cache")
                (dst / rel / "saved").write_text("original")
            (src / "Projects/demo/.worktrees/worker/proof.lean").write_text("work in progress")
            (src / ci / "run.log").write_text("keep this")
            args = M.rsync_args(CFG, root / "exclude", "stamp")
            filters = [arg for arg in args if arg.startswith("--filter=")]
            subprocess.run([M.RSYNC, "-a", "--delete-excluded", *filters, str(src) + "/", str(dst)],
                           capture_output=True, check=True)
            self.assertEqual(len(list(dst.rglob("saved"))), 4)
            self.assertEqual((dst / ci / "run.log").read_text(), "keep this")
            self.assertFalse(list(dst.rglob("new")))
            self.assertEqual((dst / "Projects/demo/.worktrees/worker/proof.lean").read_text(), "work in progress")

    @unittest.skipUnless(os.path.isfile(M.RSYNC), "requires modern rsync")
    def test_device_compiler_modules_leave_prior_copies_and_sibling_data_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = root / "source", root / "mirror"
            state = Path(".local/state/demo")
            base = state / "dd-device"
            dirs = [base / "Build/Intermediates.noindex/ExplicitPrecompiledModules",
                    base / "SDKExplicitPrecompiledModules", base / "ModuleCache.noindex/ABC"]
            for rel in dirs:
                for tree in (src, dst):
                    (tree / rel).mkdir(parents=True)
                (src / rel / "new.pcm").write_text("temporary")
                (src / rel / "keep.json").write_text("details")
                (dst / rel / "previous.pcm").write_text("previous")
            (src / state / "audio.pcm").write_text("audio")
            (src / state / "save").write_text("progress")
            exclude = root / "exclude"
            exclude.touch()
            subprocess.run([M.RSYNC, "-a", "--relative", "--delete-excluded", *M.selection_args(exclude),
                            str(src) + "/./" + str(state), str(dst)], check=True, capture_output=True)
            for rel in dirs:
                self.assertFalse((dst / rel / "new.pcm").exists())
                self.assertEqual((dst / rel / "previous.pcm").read_text(), "previous")
                self.assertEqual((dst / rel / "keep.json").read_text(), "details")
            self.assertEqual((dst / state / "audio.pcm").read_text(), "audio")
            self.assertEqual((dst / state / "save").read_text(), "progress")

    def test_a_floor_shortfall_has_no_stale_plan(self):
        rec = {"state": "ok", "paths": ["Documents"]}
        M.personal_walk(CFG, {}, [rec], 12.5, None, 100, False, False, {})
        self.assertEqual(rec["shortfall_gb"], 27.5)

    def test_stats_are_read(self):
        text = "Number of regular files transferred: 1,234\nTotal transferred file size: 5,000 bytes\n"
        self.assertEqual(M.stats(text), {"files": 1234, "bytes": 5000})


class Replicas(unittest.TestCase):
    CFG = {"hub": "hub", "volume": "Home", "encrypted": True,
           "offsite": {"name": "cloud", "status": "s.json", "source": "Home"},
           "exclude": ["/Library/Caches/", "/Projects/Big/", "/Games/ROMs/", "node_modules/", "/x/*-tmp/"]}

    def test_rows_skip_hidden_and_excluded_entries_and_carry_inner_excludes(self):
        st = {"last_success_epoch": 200, "first_success_epoch": 100, "total_bytes": 9}
        rows = M.replica_rows(self.CFG, st, ["Projects", ".ssh", "Library", "Music"])
        self.assertEqual([r["path"] for r in rows], ["Library", "Music", "Projects"])
        proj = rows[2]
        self.assertEqual(proj["except"], ["Projects/Big"])
        self.assertTrue(proj["encrypted"] and proj["verified"] and not proj.get("offsite"))

    def test_offsite_must_cover_the_latest_pass_not_only_the_first(self):
        st = {"last_success_epoch": 200, "first_success_epoch": 100, "total_bytes": 9}
        self.assertFalse(any(r.get("offsite") for r in M.replica_rows(self.CFG, st, ["Music"], held_at=50)))
        rows = M.replica_rows(self.CFG, st, ["Music"], held_at=150)
        self.assertFalse(any(r.get("offsite") for r in rows))
        rows = M.replica_rows(self.CFG, st, ["Music"], held_at=250)
        self.assertEqual([(r["volume"], bool(r.get("offsite"))) for r in rows], [("Home", False), ("cloud", True)])

    def test_no_rows_before_a_good_pass(self):
        self.assertEqual(M.replica_rows(self.CFG, {"total_bytes": 9}, ["Music"]), [])


class HubAttach(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "hub.json"
        self.cfg.write_text(json.dumps({"image": "/D/home.sparsebundle", "volname": "Home", "size": "10g",
                                        "password_cmd": "cat pw.txt", "volumes_root": "/V"}))

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def attach(calls, mounted):
        def go(image, password, wait_s, log):
            calls.append((["/usr/bin/hdiutil", "attach", image], password))
            mounted.append(True)
            return 0, ""
        return go

    def test_an_attached_image_is_left_alone(self):
        calls = []
        rc = M.hub_attach(self.cfg, run=lambda *a, **k: calls.append(a), ismount=lambda p: p == "/V/Home")
        self.assertEqual((rc, calls), (0, []))

    def test_the_password_goes_on_stdin_only_and_a_missing_image_is_created_encrypted(self):
        calls, mounted = [], []
        def run(args, **kw):
            calls.append((args, kw.get("input")))
            out = b"secret\n" if args[0] == "/bin/zsh" else b""
            return SimpleNamespace(returncode=0, stdout=out, stderr=b"")
        rc = M.hub_attach(self.cfg, run=run, ismount=lambda p: bool(mounted), exists=lambda p: False, stdin=b"",
                          attach=self.attach(calls, mounted))
        self.assertEqual(rc, 0)
        create, attach = calls[-2], calls[-1]
        self.assertIn("AES-256", create[0])
        self.assertEqual((create[1], attach[1]), (b"secret", b"secret"))
        self.assertTrue(all("secret" not in " ".join(args) for args, _ in calls))

    def test_an_unmounted_drive_never_gets_a_new_image_on_the_boot_disk(self):
        cfg = json.loads(self.cfg.read_text())
        cfg["image"] = "/V/Drive/home.sparsebundle"
        self.cfg.write_text(json.dumps(cfg))
        calls = []
        def run(args, **kw):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout=b"secret\n", stderr=b"")
        rc = M.hub_attach(self.cfg, run=run, ismount=lambda p: False, exists=lambda p: False, stdin=b"")
        self.assertEqual(rc, 1)
        self.assertFalse(any(a[0] == "/usr/bin/hdiutil" for a in calls))

    def test_a_piped_password_wins_and_password_cmd_is_not_run(self):
        calls, mounted = [], []
        def run(args, **kw):
            calls.append((args, kw.get("input")))
            return SimpleNamespace(returncode=0, stdout=b"wrong\n", stderr=b"")
        rc = M.hub_attach(self.cfg, run=run, ismount=lambda p: bool(mounted), exists=lambda p: True, stdin=b"piped\n",
                          attach=self.attach(calls, mounted))
        self.assertEqual(rc, 0)
        self.assertEqual([a[0] for a, _ in calls], ["/bin/ps", "/usr/bin/hdiutil"])
        self.assertEqual(calls[-1][1], b"piped")

    def test_an_attach_still_working_is_not_started_twice(self):
        listing = b"  77 /usr/bin/hdiutil attach -nobrowse -stdinpass /D/home.sparsebundle\n"
        started = []
        rc = M.hub_attach(self.cfg, run=lambda *a, **k: SimpleNamespace(returncode=0, stdout=listing, stderr=b""),
                          ismount=lambda p: False, exists=lambda p: True, stdin=b"x", attach=self.attach(started, []))
        self.assertEqual((rc, started), (1, []))

    def test_an_attach_of_another_image_does_not_count(self):
        listing = b"  77 /usr/bin/hdiutil attach -nobrowse -stdinpass /D/other.sparsebundle\n"
        run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=listing, stderr=b"")
        self.assertIsNone(M.attach_running("/D/home.sparsebundle", run))

    def test_a_slow_attach_is_reported_and_left_running(self):
        run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = M.hub_attach(self.cfg, run=run, ismount=lambda p: False, exists=lambda p: True, stdin=b"x",
                              attach=lambda *a: (None, ""))
        self.assertEqual(rc, 1)
        self.assertIn("left running", err.getvalue())

    def test_the_wait_ends_without_killing_the_attach(self):
        real, held = subprocess.Popen, []
        def slow(args, **kw):
            held.append(real(["/bin/sleep", "5"], **kw))
            return held[0]
        with patch.object(M.subprocess, "Popen", slow):
            code, _ = M.start_attach("/D/home.sparsebundle", b"x", 0.2, Path(self.tmp.name) / "s" / "a.log")
        try:
            self.assertIsNone(code)
            self.assertIsNone(held[0].poll())
        finally:
            held[0].kill()
            held[0].wait()


class Skips(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.patches = [patch.object(M, "STATE", self.state),
                        patch.object(M, "METERED", self.state / "METERED_LINK")]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def test_not_due_metered_battery_and_space(self):
        now = 1_800_000_000
        (self.state / "status.json").write_text(json.dumps({"last_success_epoch": now - 3600}))
        with patch.object(M.time, "time", return_value=now):
            self.assertEqual(M.run_once(CFG)["state"], "ok")
        (self.state / "status.json").write_text("{}")
        (self.state / "METERED_LINK").write_text("")
        self.assertEqual(M.run_once(CFG)["state"], "skipped: metered link")
        (self.state / "METERED_LINK").unlink()
        with patch.object(M, "on_ac", return_value=False):
            self.assertEqual(M.run_once(CFG)["state"], "skipped: on battery")
        with patch.object(M, "on_ac", return_value=True), patch.object(M, "remote_free_gb", return_value=10):
            self.assertIn("GB free at the destination", M.run_once(CFG)["state"])
        with patch.object(M, "on_ac", return_value=True), patch.object(M, "remote_free_gb", return_value=None):
            self.assertIn("unreachable", M.run_once(CFG)["state"])


class CapacitySafety(unittest.TestCase):
    def test_receiver_rechecks_capacity_inside_disk_slot(self):
        cfg = dict(CFG, required_free_gb=12, free_path='/Volumes/D')
        args = M.rsync_args(cfg, Path('/tmp/ex'), 'stamp')
        remote = args[args.index('--rsync-path') + 1]
        self.assertIn('disk-slot', remote)
        self.assertIn('destination reserve changed', remote)
        self.assertIn('exit 75', remote)

    def test_failed_placeholder_scan_is_not_an_empty_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp); (home/'Desktop').mkdir()
            with self.assertRaises(RuntimeError):
                M.dataless(home, ['Desktop'], run=lambda *a, **k: SimpleNamespace(returncode=1, stdout=''))


class CapacityFigures(unittest.TestCase):
    """Free space at the destination is what macOS can hand out: `df`'s figure plus what the hub purges on
    demand. The script home-mirror sends runs for real here, against a temporary home that stands in for the
    hub's, with a shell script in place of the hub's `avail-important` (so no Xcode and no second Mac).
    Nothing here runs ssh: the command home-mirror would send is run by `hub()`, in a local shell."""
    PURGEABLE = 51 * 10 ** 9

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = dict(CFG, dest=str(self.home / "laptop-home"))
        # A call that starts a command of its own fails here instead of reaching this Mac's ssh or rsync.
        self.shell_run = subprocess.run
        trip = patch.object(subprocess, "run", side_effect=AssertionError("a test started a real command"))
        trip.start()
        self.addCleanup(trip.stop)

    def install_helper(self):
        """The hub's `avail-important`: answers as the real one does on a disk with 51 GB of purgeable content."""
        helper = self.home / ".local/bin/avail-important"
        helper.parent.mkdir(parents=True)
        helper.write_text("#!/bin/sh\n"
                          "plain=$(df -Pk \"$1\" | awk 'NR==2 {print $4}')\n"
                          f"echo $((plain * 1024 + {self.PURGEABLE}))\n")
        helper.chmod(0o755)

    def hub_env(self):
        return dict(os.environ, HOME=str(self.home))

    def hub(self):
        """A run() in place of ssh, for `cfg["hub"]`: what home-mirror asks it to run there, it runs here in a
        local shell. It only answers the request it was written for, so a changed command line is a failure
        here and never a command sent somewhere else."""
        def run(args, **kw):
            self.assertEqual(args[:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.cfg["hub"]])
            self.assertEqual(len(args), 7)
            done = self.shell_run(["/bin/sh", "-c", args[6]], capture_output=True, text=True, env=self.hub_env())
            # Kept for the message when the shell's answer gives no figure.
            self.said = f"exit {done.returncode}, stdout {done.stdout!r}, stderr {done.stderr!r}"
            return done
        return run

    def hub_free(self):
        """remote_free_gb as the hub's shell answers it here. No figure is a failure that quotes that shell."""
        free = M.remote_free_gb(self.cfg, run=self.hub())
        self.assertIsNotNone(free, f"the hub's shell gave no usable figure: {getattr(self, 'said', 'it was not asked')}")
        return free

    def test_the_hub_answers_two_figures_and_the_copy_goes_by_the_second(self):
        def answering(stdout, code=0):
            return lambda args, **kw: SimpleNamespace(returncode=code, stdout=stdout, stderr="")
        self.assertAlmostEqual(M.remote_free_gb(self.cfg, run=answering("16503906 66406250\n")), 66406250 * 1024 / 1e9)
        self.assertAlmostEqual(M.remote_free_gb(self.cfg, run=answering("16503906 16503906\n")), 16503906 * 1024 / 1e9)
        self.assertIsNone(M.remote_free_gb(self.cfg, run=answering("16503906\n")))   # no figure: no destination
        self.assertIsNone(M.remote_free_gb(self.cfg, run=answering("", code=255)))   # hub unreachable

    def test_purgeable_room_at_the_destination_counts_once_the_hub_has_the_helper(self):
        plain = self.hub_free()
        st = os.statvfs(self.home)
        # This is the disk of a Mac at work: free space moves between two looks. What the helper adds is 51 GB.
        self.assertAlmostEqual(plain, st.f_bavail * st.f_frsize / 1e9, delta=5)
        self.install_helper()
        self.assertAlmostEqual(self.hub_free(), plain + self.PURGEABLE / 1e9, delta=5)

    def test_the_reserve_recheck_inside_the_disk_slot_reads_the_same_figure(self):
        plain = self.hub_free()
        # Needs 20 GB more than df shows: not copied without the helper, copied with 51 GB of purgeable room.
        cfg = dict(self.cfg, required_free_gb=plain + 20, slice_s=1800)
        sender = self.home / "rsync"
        sender.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        sender.chmod(0o755)
        with patch.object(M, "REMOTE_RSYNC", str(sender)):
            args = M.rsync_args(cfg, Path("/tmp/ex"), "stamp")
        parts = shlex.split(args[args.index("--rsync-path") + 1])
        self.assertIn("disk-slot", parts[0])
        script = parts[parts.index("-c") + 1]
        self.assertEqual(parts[parts.index("-c") + 2:], ["home-mirror", str(self.home)])

        def received():
            # rsync's own arguments follow the two the script was given; the copy must get exactly those.
            return self.shell_run(["/bin/sh", "-c", script, "home-mirror", str(self.home), "--server", "-sender", "."],
                                  capture_output=True, text=True, env=self.hub_env())
        held = received()
        self.assertEqual((held.returncode, held.stderr.strip()), (75, "destination reserve changed"))
        self.install_helper()
        copied = received()
        self.assertEqual(copied.stderr.strip(), M.SLOT_READY)
        self.assertEqual((copied.returncode, copied.stdout.splitlines()), (0, ["--server", "-sender", "."]))

    def test_a_destination_with_purgeable_room_is_not_skipped(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        patches = [patch.object(M, "STATE", Path(state.name)),
                   patch.object(M, "METERED", Path(state.name) / "METERED_LINK"),
                   patch.object(M, "on_ac", return_value=True),
                   patch.object(M, "idle_allowed", return_value=True),
                   patch.object(M, "priority_busy", return_value=False)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        def run(free, **cfg):
            """One forced run with `free` GB at the destination: its state, and how many copies started."""
            with patch.object(M, "remote_free_gb", return_value=float(free)), patch.object(M, "copy_pass") as copy:
                status = M.run_once(dict(self.cfg, **cfg), force=True)
            return status.get("state"), copy.call_count

        # 17 GB by df: under the 40 GB floor. The same disk with 51 GB purgeable on demand has room.
        self.assertEqual(run(17), ("skipped: 17 GB free at the destination (floor 40)", 0))
        self.assertEqual(run(68), (None, 1))
        # A first-ever pass waits for first_pass_free_gb, and still keeps min_free_gb as its floor.
        first = dict(first_pass_free_gb=50, min_free_gb=45)
        self.assertEqual(run(17, **first), ("waiting for space: 17 GB free, first pass needs 50", 0))
        self.assertEqual(run(47, **first), ("waiting for space: 47 GB free, first pass needs 50", 0))
        self.assertEqual(run(68, **first), (None, 1))


class SharedLaptopInUse(unittest.TestCase):
    def allowed(self, idle_s, other_login, **cfg):
        """Whether a copy may go on, `idle_s` after the last touch, with another account's login on the screen or not."""
        text = "" if idle_s is None else f'"HIDIdleTime" = {idle_s * 10**9}'
        uid = os.getuid() + (1 if other_login else 0)
        with patch.object(M.os, "stat", return_value=SimpleNamespace(st_uid=uid)), \
                patch.object(M.subprocess, "run", return_value=SimpleNamespace(stdout=text)):
            return M.idle_allowed(dict({"require_idle": True, "idle_seconds": 300}, **cfg))

    def test_another_login_on_the_screen_blocks_unless_the_setting_says_otherwise(self):
        self.assertTrue(self.allowed(400, False))
        self.assertFalse(self.allowed(200, False))
        self.assertFalse(self.allowed(64576, True))       # as before: no setting, no copy

    def test_with_the_setting_an_untouched_mac_is_free_whoever_is_logged_in(self):
        cfg = {"other_login_idle_seconds": 3600}
        self.assertTrue(self.allowed(3600, True, **cfg))
        self.assertFalse(self.allowed(3599, True, **cfg))
        self.assertFalse(self.allowed(None, True, **cfg))  # no reading counts as in use
        self.assertFalse(self.allowed(200, True, other_login_idle_seconds=60))  # never laxer than idle_seconds
        self.assertTrue(self.allowed(400, False, **cfg))   # one's own login keeps the short limit


class BackupScheduling(unittest.TestCase):
    def test_recent_impossible_plan_only_defers_and_expires(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp);log=state/'preflight.log'
            log.write_text('Total transferred file size: 900,000,000,000 bytes\n')
            os.utime(log,(1000,1000))
            with patch.object(M,'STATE',state):
                self.assertIn('waiting for space',M.cached_capacity(dict(CFG,min_free_gb=150),500,1100)['state'])
                self.assertIsNone(M.cached_capacity(dict(CFG,min_free_gb=150),1200,1100))
                self.assertIsNone(M.cached_capacity(dict(CFG,min_free_gb=150),500,30000))

    def simulated_receiver(self, script, require_ac=False):
        cfg = dict(CFG, require_ac=require_ac, slice_s=1)
        args = M.rsync_args(cfg, Path("/tmp/ex"), "stamp")
        remote = args[args.index("--rsync-path") + 1]
        with tempfile.TemporaryFile(mode="w+") as buf, patch.object(M, "METERED", M.HOME / "metered"):
            res = M.guarded_copy([sys.executable, "-c", script, "--rsync-path", remote], buf, cfg)
            buf.seek(0)
            return res.returncode, buf.read()

    def test_slot_queue_does_not_spend_copy_slice(self):
        code, text = self.simulated_receiver(
            f"import sys,time; time.sleep(1.35); print({M.SLOT_READY!r},file=sys.stderr,flush=True); time.sleep(.3)")
        self.assertEqual(code, 0, text)
        self.assertIn(M.SLOT_READY, text)

    def test_slow_receiver_still_yields_after_acquisition(self):
        code, text = self.simulated_receiver(
            f"import time; print({M.SLOT_READY!r},flush=True); time.sleep(5)")
        self.assertEqual(code, 75)
        self.assertIn("Slice used (1s)", text)

    def test_slot_queue_is_bounded_and_still_checks_activity(self):
        with patch.object(M, "SLOT_WAIT_S", .5):
            code, text = self.simulated_receiver("import time; time.sleep(5)")
        self.assertEqual(code, 75)
        self.assertIn("not started", text)
        self.assertNotIn("Slice used", text)
        with patch.object(M, "idle_allowed", return_value=False):
            code, text = self.simulated_receiver("import time; time.sleep(5)")
        self.assertEqual(code, 75)
        self.assertIn("Deferred:", text)

    def test_a_charger_out_for_a_moment_does_not_end_a_copy(self):
        """31 Dec 2026: half a minute on battery ended a copy that had queued three hours for the drive."""
        def copy(answers, grace, seconds):
            seen = iter(answers)
            with patch.object(M, "POWER_GRACE_S", grace), \
                    patch.object(M, "on_ac", side_effect=lambda: next(seen, answers[-1])) as asked:
                code, text = self.simulated_receiver(f"import time; time.sleep({seconds})", require_ac=True)
            return code, "power or network" in text, asked.call_count
        code, stopped, asked = copy([True, False, False, True], .6, 1.8)
        self.assertEqual((code, stopped), (0, False))
        self.assertGreater(asked, 3)                                # it did see the charger out and back
        self.assertEqual(copy([True, False], .6, 6)[:2], (75, True))

    def test_guarded_copy_stops_cleanly_on_slice(self):
        import sys
        cfg = dict(CFG, require_ac=False, slice_s=1)
        with tempfile.TemporaryFile(mode="w+") as buf:
            res = M.guarded_copy([sys.executable, "-c", "import time; time.sleep(10)"], buf, cfg)
            buf.seek(0)
            out = buf.read()
        self.assertEqual(res.returncode, 75)
        self.assertIn("Slice used (1s)", out)

    def test_run_once_records_slice_used_without_marking_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            home = Path(tmp) / "home"
            home.mkdir()
            cfg = dict(CFG, require_ac=False, skip_dataless=[], slice_s=1)
            def fake_copy(args, handle, _cfg):
                handle.write("\nSlice used (1800s); partial copy retained, continues next pass.\n")
                return SimpleNamespace(returncode=75)
            with patch.object(M, "STATE", state), \
                 patch.object(M, "METERED", state / "METERED_LINK"), \
                 patch.object(M, "HOME", home), \
                 patch.object(M, "remote_free_gb", return_value=500.0), \
                 patch.object(M, "guarded_copy", side_effect=fake_copy):
                st = M.run_once(cfg)
            self.assertEqual(st["state"], "slice used, continues")
            self.assertNotIn("last_success_epoch", st)

    def test_disk_slot_busy_in_preflight_is_deferred_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            cfg = dict(CFG, preflight_space=True)
            def fake_copy(args, handle, _cfg):
                handle.write("disk-slot: disk7 is busy, pid 123 has waited longer; home-mirror not started\n")
                return SimpleNamespace(returncode=12)
            with patch.object(M, "STATE", state), \
                 patch.object(M, "METERED", state / "METERED_LINK"), \
                 patch.object(M, "on_ac", return_value=True), \
                 patch.object(M, "remote_free_gb", return_value=500.0), \
                 patch.object(M, "dataless", return_value=[]), \
                 patch.object(M, "guarded_copy", side_effect=fake_copy):
                st = M.run_once(cfg)
            self.assertEqual(st["state"], "deferred: hub disk busy (disk-slot)")

    def test_busy_or_unknown_hub_priority_lock_defers_new_copy(self):
        cfg=dict(CFG,hub_priority_lock='/state/archive/run.lock')
        self.assertFalse(M.priority_busy(CFG,run=lambda *a,**kw: self.fail('unexpected call')))
        self.assertTrue(M.priority_busy(cfg,run=lambda *a,**kw: SimpleNamespace(returncode=75)))
        self.assertFalse(M.priority_busy(cfg,run=lambda *a,**kw: SimpleNamespace(returncode=0)))

    def test_a_look_that_did_not_get_through_is_made_again_before_a_copy_is_put_off(self):
        cfg = dict(CFG, hub_priority_lock="/state/archive/run.lock")
        def look(*answers):
            left, waits = list(answers), []
            def run(*a, **kw):
                got = left.pop(0)
                if isinstance(got, Exception):
                    raise got
                return SimpleNamespace(returncode=got)
            return M.priority_busy(cfg, run=run, wait=waits.append), len(waits), len(left)
        self.assertEqual(look(255, 0), (False, 1, 0))
        self.assertEqual(look(M.subprocess.TimeoutExpired("ssh", 30), 255, 0), (False, 2, 0))
        self.assertEqual(look(255, 255, 255), (True, 2, 0))        # unreachable: as before, no copy
        self.assertEqual(look(75, 0), (True, 0, 1))                 # really held: no second look

    def test_two_laptops_looking_at_the_priority_lock_at_once_do_not_defer_each_other(self):
        # Each look holds the lock while `true` runs. Without a wait the second one was put off for an hour.
        asked = []
        M.priority_busy(dict(CFG, hub_priority_lock="/state/archive/run.lock"),
                        run=lambda args, **kw: asked.append((args[-1], kw["timeout"])) or SimpleNamespace(returncode=0))
        command, timeout = asked[0]
        wait = int(command.split("lockf -t ")[1].split()[0])
        self.assertTrue(0 < wait < timeout - 10, command)   # and never longer than the ssh call may take


class HubTrigger(unittest.TestCase):
    def test_unreachable_peer_exits_zero_and_skips_run(self):
        import io
        buf, calls = io.StringIO(), []
        def run(args, **kw):
            calls.append(args)
            return SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect timed out")
        rc = M.hub_trigger("peer-host", run=run, out=buf)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("unreachable", buf.getvalue())

    def test_reachable_peer_runs_remote_home_mirror_and_propagates_exit_code(self):
        for remote_rc in (0, 1):
            calls = []
            def run(args, **kw):
                calls.append(args)
                return SimpleNamespace(returncode=0 if args[-1] == "true" else remote_rc, stdout="", stderr="")
            rc = M.hub_trigger("peer-host", run=run)
            self.assertEqual(rc, remote_rc)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][-1], '"$HOME/.local/bin/home-mirror" run')


PLACEMENT = """
[[dataset]]
name = "Projects"
class = "personal-unique"
paths = ["Projects"]

[[dataset]]
name = "Documents"
class = "personal-unique"
paths = ["Documents"]

[[dataset]]
name = "Music"
class = "personal-unique"
paths = ["Music/Liked", "Music/Gone"]

[[dataset]]
name = "Old phone"
class = "personal-unique"
paths = ["Pictures/Old"]

[[dataset]]
name = "Games"
class = "re-obtainable"
paths = ["Games"]
"""
GB = 10**9
SIZES = {"Projects": 400, "Documents": 20, "Music/Liked": 10, "Notes": 1, "Documents/Scans": 1}   # GB each folder holds
SLICE = (75, "\nSlice used (1800s); partial copy retained, continues next pass.\n")
STOPPED = (75, "\nDeferred: laptop activity, power or network changed; partial copy retained.\n")


@unittest.skipUnless(READS_TOML, "no python3 with tomllib on this Mac")
class PersonalPass(unittest.TestCase):
    """A home with three personal data sets present (a big one declared first), one path absent,
    one set excluded, and a folder that can be had again. The hub is a fake: each rsync is
    recorded, a plan answers with what is still to send, and a copy uses up the hub's free space."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home, self.state = Path(self.tmp.name) / "home", Path(self.tmp.name) / "state"
        for rel in ("Projects", "Documents", "Music/Liked", "Music/Other", "Pictures/Old", "Games", ".config/fleet"):
            (self.home / rel).mkdir(parents=True)
        self.placement = self.home / ".config/fleet/placement.toml"
        self.placement.write_text(PLACEMENT)
        self.cfg = dict(CFG, require_ac=False, skip_dataless=[], slice_s=1800, first_pass_free_gb=850,
                        exclude=["/Library/Caches/", "/Pictures/Old/"])
        self.calls, self.free, self.to_send = [], 0.0, dict(SIZES)
        self.count = {}   # files per folder in a local measure (5 where not named)
        self.measured, self.can_measure = [], False   # most tests are about the plan made on the hub
        self.patches = [patch.object(M, "STATE", self.state), patch.object(M, "HOME", self.home),
                        patch.object(M, "METERED", self.state / "METERED_LINK")]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def run_once(self, free=None, stops=None, dry=False, full=True, force=False, **cfg):
        """One run. `free` sets the hub's free GB; `stops` maps a set's path (or "full") to how its copy ends."""
        if free is not None:
            self.free = float(free)

        def fake_copy(args, handle, used_cfg):
            sources = [arg.split("/./", 1)[1] for arg in args if "/./" in arg]
            which = ",".join(sources) if "--relative" in args else "full"
            if "--rsync-path" not in args:   # measured on the laptop itself, never on the hub
                self.measured.append(which)
                if "measure" in (stops or {}):
                    handle.write(stops["measure"][1])
                    return SimpleNamespace(returncode=stops["measure"][0])
                handle.write(f"Number of regular files transferred: {sum(self.count.get(s, 5) for s in sources):,}\n"
                             f"Total transferred file size: {sum(SIZES[s] for s in sources) * GB:,} bytes\n")
                return SimpleNamespace(returncode=0 if self.can_measure else 23)
            step = "plan" if "--dry-run" in args else "copy"
            self.calls.append((which, step, args, used_cfg.get("slice_s")))
            if step == "copy" and which in (stops or {}):
                handle.write(stops[which][1])
                return SimpleNamespace(returncode=stops[which][0])
            total = sum(SIZES[s] for s in sources) if sources else 700
            send = sum(self.to_send[s] for s in sources) if sources else 700
            handle.write(f"Number of regular files transferred: 5\nTotal file size: {total * GB:,} bytes\n"
                         f"Total transferred file size: {send * GB:,} bytes\n")
            if step == "copy":
                self.free -= send
                self.to_send.update({s: 0 for s in sources})
            return SimpleNamespace(returncode=0)

        with patch.object(M, "remote_free_gb", side_effect=lambda cfg: self.free), \
             patch.object(M, "guarded_copy", side_effect=fake_copy):
            status = M.run_once(dict(self.cfg, **cfg), force=force, dry=dry, full=full)
        if not dry:
            M.write_status(status)
        return status

    def steps(self):
        return [(which, step) for which, step, _, _ in self.calls]

    def states(self, status):
        return {s["name"]: s["state"] for s in status["personal"]["sets"]}

    def test_subset_fits_without_crediting_its_parent_or_the_full_pass(self):
        (self.home / "Documents/Scans").mkdir()
        self.to_send["Documents/Scans"] = 1
        st = self.run_once(free=45, personal_subsets={"small": ["Documents/Scans"]})
        self.assertIn(("Documents/Scans", "copy"), self.steps())
        self.assertEqual(self.states(st)["Subset small"], "ok")
        self.assertTrue(self.states(st)["Documents"].startswith("waiting for space"))
        # Placement must not infer a full parent replica from a successful child.
        self.assertEqual(st["personal"]["copied_paths"], [])
        self.assertNotIn("last_success_epoch", st["personal"])
        self.assertNotIn("last_success_epoch", st)

    def test_subset_is_bounded_by_placement_exclusions_links_and_the_reserve(self):
        (self.home / "Documents/Scans").mkdir()
        (self.home / "Documents/alias").symlink_to(self.home / "Games")
        (self.home / "Documents/omit").mkdir()
        self.cfg["exclude"].append("/Documents/omit/")
        self.to_send["Documents/Scans"] = 1
        st = self.run_once(free=41, personal_subsets={"small": [
            "Documents/Scans", "Documents/alias", "Documents/omit", "Games/foo", "Documents/absent"]})
        row = next(s for s in st["personal"]["sets"] if s["name"] == "Subset small")
        self.assertEqual(row["paths"], ["Documents/Scans"])
        self.assertTrue(row["state"].startswith("waiting for space"))
        self.assertNotIn(("Documents/Scans", "copy"), self.steps())
        self.assertEqual(st["personal"]["planned_bytes"], 430 * GB)

    def test_invalid_subset_paths_and_log_collisions_are_rejected(self):
        for groups in ({"a": ["Documents/../Games"]}, {"a": ["Documents/*"]},
                       {"a": ["Documents/a"], "A": ["Documents/b"]}):
            with self.assertRaises(ValueError):
                M.personal_sets(dict(self.cfg, personal_subsets=groups))

    def test_a_big_first_set_waits_and_the_small_sets_after_it_are_copied(self):
        st = self.run_once(free=100)   # Projects needs 400 x 1.1 + the 40 GB reserve
        personal = st["personal"]
        self.assertEqual(self.states(st), {
            "Projects": "waiting for space: 100.0 GB free, this set needs 480.0 GB including reserve",
            "Documents": "ok", "Music": "ok"})
        self.assertEqual(self.steps(), [("Projects", "plan"), ("Documents", "plan"), ("Documents", "copy"),
                                        ("Music/Liked", "plan"), ("Music/Liked", "copy")])
        self.assertEqual((personal["sets_total"], personal["sets_copied"], personal["sets_waiting"]), (3, 2, 1))
        self.assertEqual(personal["copied_paths"], ["Documents", "Music/Liked"])
        self.assertNotIn("last_success_epoch", personal)   # not every set is copied
        self.assertTrue(personal["state"].startswith("waiting for space"), personal["state"])
        self.assertTrue(personal["state"].endswith("[Projects]; 2 of 3 sets copied"), personal["state"])
        big, small = personal["sets"][0], personal["sets"][1]
        self.assertEqual((big["name"], big["paths"], big["planned_bytes"]), ("Projects", ["Projects"], 400 * GB))
        self.assertAlmostEqual(big["required_free_gb"], 480.0)
        self.assertAlmostEqual(big["shortfall_gb"], 380.0)
        self.assertEqual(big["destination_free_gb"], 100)
        self.assertNotIn("last_success_epoch", big)
        self.assertTrue(small["last_success_epoch"])
        self.assertEqual((personal["planned_bytes"], round(personal["required_free_gb"])), (400 * GB, 480))
        # Only the copied sets are copies for placement; the full pass waits as it always did.
        rows = M.replica_rows(dict(self.cfg, offsite={}), st, ["Documents", "Music", "Projects"])
        self.assertEqual([r["path"] for r in rows], ["Documents", "Music/Liked"])
        self.assertIn("first pass needs 850", st["state"])
        self.assertNotIn("last_success_epoch", st)

    def test_a_small_set_gets_time_to_finish(self):
        self.can_measure = True
        with patch.object(M, "SMALL_SET_BYTES", 15 * GB):   # Music is 10, Documents 20
            self.run_once(free=100)
        turns = {which: slice_s for which, step, _, slice_s in self.calls if step == "copy"}
        self.assertEqual({w: turns[w] for w in turns if w in ("Documents", "Music/Liked")},
                         {"Documents": 1800, "Music/Liked": 5400})
        self.assertEqual(M.turn_s(dict(slice_s=0), 1), 0)   # no slices at all stays no slices

    def small_sets(self, limit=40, **cfg):
        """Projects (400) is too big to share a turn; Documents (20) and Music (10) fit in one."""
        self.can_measure = True
        limits = patch.object(M, "BATCH_BYTES", limit * GB)
        limits.start()
        self.addCleanup(limits.stop)
        self.cfg.update(cfg)

    def test_small_sets_share_one_turn_and_each_is_credited_with_its_own_size(self):
        self.small_sets()
        st = self.run_once(free=2000, full=False)
        self.assertEqual(self.steps(), [("Projects", "copy"), ("Documents,Music/Liked", "copy")])
        args = self.calls[1][2]
        self.assertEqual(args[-3:], [f"{self.home}/./Documents", f"{self.home}/./Music/Liked",
                                     "hub:/Volumes/D/laptop-home/"])
        self.assertIn("-ge " + str(int((30 * 1.1 + 40) * 1e9 / 1024)), args[args.index("--rsync-path") + 1])
        projects, documents, music = st["personal"]["sets"]
        self.assertEqual([(s["state"], s["total_bytes"]) for s in (documents, music)], [("ok", 20 * GB), ("ok", 10 * GB)])
        self.assertTrue(documents["last_success_epoch"] and music["first_success_epoch"])
        self.assertEqual(st["personal"]["total_bytes"], 430 * GB)   # what each holds, not the batch once per set
        self.assertEqual({k: st["personal"]["last_batch"][k] for k in ("sets", "state", "bytes")},
                         {"sets": ["Documents", "Music"], "state": "ok", "bytes": 30 * GB})

    def test_sets_too_long_for_a_shared_turn_go_alone(self):
        self.small_sets(limit=25)   # the two together are 30
        self.run_once(free=2000, full=False)
        self.assertEqual(self.steps(), [("Projects", "copy"), ("Documents", "copy"), ("Music/Liked", "copy")])

    def test_a_shared_turn_is_bounded_by_the_time_it_takes_at_this_macs_speed(self):
        # 30 GB in BATCH_S needs 32,552 KiB/s or more.
        for kib, copies in ((32000, ["Documents", "Music/Liked"]), (33000, ["Documents,Music/Liked"])):
            with self.subTest(kib=kib), tempfile.TemporaryDirectory() as state, \
                 patch.object(M, "STATE", Path(state)), patch.object(M, "BATCH_S", 900):
                self.small_sets(bwlimit_kib=kib)
                self.calls.clear()
                self.run_once(free=2000, full=False)
                self.assertEqual([w for w, step in self.steps() if step == "copy"], ["Projects", *copies])

    def test_a_set_of_very_many_small_files_goes_alone(self):
        self.small_sets()
        self.count["Documents"] = M.BATCH_FILES + 1   # few bytes, hours of a slow disk
        self.run_once(free=2000, full=False)
        self.assertEqual(self.steps(), [("Projects", "copy"), ("Documents", "copy"), ("Music/Liked", "copy")])

    def test_sets_that_only_fit_one_by_one_are_not_added_up(self):
        self.small_sets()
        self.run_once(free=65, full=False)   # 20 needs 62 with the reserve; both need 73
        self.assertNotIn(("Documents,Music/Liked", "copy"), self.steps())
        self.assertIn(("Documents", "copy"), self.steps())

    def test_a_failed_batch_credits_no_set_and_each_then_goes_alone(self):
        self.small_sets()
        st = self.run_once(free=2000, full=False, stops={"Documents,Music/Liked": (23, "some files could not be read\n")})
        self.assertTrue(all(self.states(st)[n].startswith("failed: rsync exit 23") for n in ("Documents", "Music")))
        self.assertFalse(any(s.get("last_success_epoch") for s in st["personal"]["sets"][1:]))
        self.calls.clear()
        st = self.run_once(full=False, stops={"Music/Liked": (23, "")})   # the bad one no longer holds back the good one
        self.assertEqual(self.steps(), [("Documents", "copy"), ("Music/Liked", "copy")])
        self.assertEqual(self.states(st)["Documents"], "ok")
        self.calls.clear()
        self.run_once(full=False, force=True)   # Documents may share again, Music not until it has gone through
        self.assertEqual([w for w, step in self.steps() if step == "copy"], ["Projects", "Documents", "Music/Liked"])

    def test_a_batch_stopped_part_way_credits_no_set_and_each_has_used_a_turn(self):
        self.small_sets()
        st = self.run_once(free=2000, stops={"Documents,Music/Liked": SLICE})
        self.assertEqual([(s["state"], s["slice_hits"]) for s in st["personal"]["sets"][1:]],
                         [("slice used, continues", 1)] * 2)
        self.assertNotIn("full", [w for w, _ in self.steps()])   # the turn is given up, as for one set
        self.assertFalse(any(s.get("last_success_epoch") for s in st["personal"]["sets"][1:]))

    def test_a_set_inside_another_in_the_same_batch_is_sent_once(self):
        self.small_sets()
        (self.home / "Documents/Scans").mkdir()
        self.placement.write_text(PLACEMENT + '\n[[dataset]]\nname = "Scans"\nclass = "personal-unique"\n'
                                              'paths = ["Documents/Scans"]\n')
        st = self.run_once(free=2000, full=False)
        self.assertEqual(self.steps(), [("Projects", "copy"), ("Documents,Music/Liked", "copy")])
        self.assertEqual(self.states(st)["Scans"], "ok")

    def test_an_empty_set_rides_along_and_is_not_credited_without_the_hub(self):
        self.small_sets()
        with patch.dict(SIZES, {"Documents": 0}):
            st = self.run_once(free=2000, full=False, stops={"Documents,Music/Liked": STOPPED})
        self.assertNotIn("last_success_epoch", st["personal"]["sets"][1])

    def test_a_set_that_fits_whole_waits_for_the_drive_once_not_twice(self):
        self.can_measure = True
        st = self.run_once(free=100)   # Documents 20 and Music 10 fit whole; Projects (400) does not
        self.assertEqual(self.steps(), [("Projects", "plan"), ("Documents", "copy"), ("Music/Liked", "copy")])
        self.assertEqual(self.states(st)["Documents"], "ok")
        small = st["personal"]["sets"][1]
        self.assertEqual((small["planned_bytes"], round(small["required_free_gb"])), (20 * GB, 62))
        copy = next(args for which, step, args, _ in self.calls if (which, step) == ("Documents", "copy"))
        self.assertIn("-ge " + str(int(62 * 1e9 / 1024)), copy[copy.index("--rsync-path") + 1])   # rechecked on the hub
        self.calls.clear(), self.measured.clear()
        self.run_once(full=False, preflight_cache_h=-1)   # -1: the last plan is already old
        self.assertEqual((self.measured, self.steps()), ([], [("Projects", "plan")]))   # known to be too big

    def test_a_set_too_big_to_send_whole_is_still_planned_against_what_the_hub_holds(self):
        self.can_measure, self.to_send["Projects"] = True, 3   # 400 GB in all, 3 of it new
        st = self.run_once(free=100, full=False)
        self.assertEqual(self.states(st)["Projects"], "ok")
        self.assertEqual(self.steps()[:2], [("Projects", "plan"), ("Projects", "copy")])

    def test_a_dry_run_reports_the_real_plan(self):
        self.can_measure = True
        self.run_once(free=2000, dry=True, full=False)
        self.assertEqual((self.measured, {step for _, step in self.steps()}), ([], {"plan"}))

    def test_the_local_measure_counts_what_a_copy_would_send_and_touches_nothing(self):
        (self.home / "Documents/a.txt").write_bytes(b"x" * 1000)
        (self.home / "Documents/cache").mkdir()
        (self.home / "Documents/cache/b.bin").write_bytes(b"x" * 5000)
        (self.home / "Music/Liked/c.m4a").write_bytes(b"x" * 300)
        self.state.mkdir(exist_ok=True)
        exclude = self.state / "exclude.txt"
        exclude.write_text("/Documents/cache/\n")
        got = M.whole_bytes(self.cfg, exclude, ["Documents", "Music/Liked"], self.state / "size.log")
        self.assertEqual(got, 1300)
        self.assertIsNone(M.whole_bytes(self.cfg, exclude, ["Gone"], self.state / "size.log"))

    def test_each_set_is_checked_against_what_is_free_after_the_sets_before_it(self):
        self.to_send["Music/Liked"] = 40   # 84 GB with headroom and reserve: fits in 100, not in the 80 left
        st = self.run_once(free=100)
        self.assertEqual(self.states(st)["Documents"], "ok")
        self.assertEqual(self.states(st)["Music"],
                         "waiting for space: 80.0 GB free, this set needs 84.0 GB including reserve")
        self.assertNotIn(("Music/Liked", "copy"), self.steps())

    def test_a_priority_field_moves_a_set_and_the_files_order_breaks_ties(self):
        self.assertEqual([s["name"] for s in M.personal_sets(self.cfg)["sets"]], ["Projects", "Documents", "Music"])
        self.placement.write_text(PLACEMENT.replace('name = "Music"', 'name = "Music"\npriority = -1')
                                  .replace('name = "Projects"', 'name = "Projects"\npriority = 5'))
        self.assertEqual([s["name"] for s in M.personal_sets(self.cfg)["sets"]], ["Music", "Documents", "Projects"])
        self.run_once(free=2000)
        self.assertEqual([which for which, step in self.steps() if step == "copy"],
                         ["Music/Liked", "Documents", "Projects", "full"])

    def test_a_set_that_uses_its_slice_ends_the_run_and_the_next_run_resumes_at_it(self):
        st = self.run_once(free=2000, stops={"Documents": SLICE})
        self.assertEqual(self.states(st), {"Projects": "ok", "Documents": "slice used, continues",
                                           "Music": "queued: Documents goes first"})
        self.assertEqual(self.steps(), [("Projects", "plan"), ("Projects", "copy"),
                                        ("Documents", "plan"), ("Documents", "copy")])
        self.assertEqual([slice_s for _, _, _, slice_s in self.calls], [0, 1800, 0, 1800])   # plans are not sliced
        self.assertEqual(st["state"], "deferred: personal pass goes first (Documents: slice used, continues)")
        self.assertNotIn("last_success_epoch", st["personal"]["sets"][1])
        self.calls.clear()
        st = self.run_once()   # Projects is done for this cycle: not planned, not copied again
        self.assertEqual(self.steps(), [("Documents", "plan"), ("Documents", "copy"),
                                        ("Music/Liked", "plan"), ("Music/Liked", "copy"), ("full", "copy")])
        self.assertEqual((st["personal"]["state"], st["state"]), ("ok", "ok"))
        self.assertTrue(st["personal"]["last_success_epoch"])

    def test_a_repeatedly_sliced_first_set_yields_so_later_sets_can_copy(self):
        # Run 1 & 2: Projects (first) exhausts its slice twice (slice_hits reaches slice_yield_after=2).
        st = self.run_once(free=2000, stops={"Projects": SLICE})
        self.assertEqual(st["personal"]["sets"][0]["slice_hits"], 1)
        self.calls.clear()
        st = self.run_once(stops={"Projects": SLICE})
        self.assertEqual(self.steps(), [("Projects", "plan"), ("Projects", "copy")])
        self.assertEqual(st["personal"]["sets"][0]["slice_hits"], 2)
        # Run 3: Projects rotates behind Documents and Music; both complete and Projects still gets a turn after.
        self.calls.clear()
        st = self.run_once(stops={"Projects": SLICE})
        self.assertEqual(self.steps(), [("Documents", "plan"), ("Documents", "copy"),
                                        ("Music/Liked", "plan"), ("Music/Liked", "copy"),
                                        ("Projects", "plan"), ("Projects", "copy")])
        self.assertEqual(self.states(st), {"Projects": "slice used, continues", "Documents": "ok", "Music": "ok"})
        self.assertEqual(st["personal"]["copied_paths"], ["Documents", "Music/Liked"])
        self.assertEqual(st["personal"]["sets"][0]["slice_hits"], 3)
        # Run 4: Projects finishes and clears slice_hits.
        self.calls.clear()
        st = self.run_once()
        self.assertEqual((st["personal"]["state"], st["state"]), ("ok", "ok"))
        self.assertNotIn("slice_hits", st["personal"]["sets"][0])

    def test_slice_yield_after_one_rotates_after_a_single_slice(self):
        self.run_once(free=2000, stops={"Projects": SLICE}, slice_yield_after=1)
        self.calls.clear()
        st = self.run_once(stops={"Projects": SLICE}, slice_yield_after=1)
        self.assertEqual([w for w, step in self.steps() if step == "copy"], ["Documents", "Music/Liked", "Projects"])
        self.assertEqual(st["personal"]["copied_paths"], ["Documents", "Music/Liked"])

    def test_a_copy_stopped_by_the_laptop_is_deferred_not_failed(self):
        st = self.run_once(free=2000, stops={"Documents": STOPPED})
        self.assertEqual(self.states(st)["Documents"], M.STOPPED)
        self.assertTrue(M.STOPPED.startswith("deferred"))
        self.assertTrue(st["personal"]["state"].startswith("deferred"), st["personal"]["state"])
        self.assertEqual(self.states(st)["Music"], "queued: Documents goes first")
        self.assertNotIn(("full", "copy"), self.steps())
        self.assertTrue(st["state"].startswith("deferred: personal pass goes first"), st["state"])
        # The full pass reads the same stop the same way.
        self.placement.unlink()
        (self.state / "status.json").unlink()
        self.assertEqual(self.run_once(free=2000, stops={"full": STOPPED})["state"], M.STOPPED)

    def test_a_stopped_set_has_used_a_turn_like_a_slice(self):
        for n in (1, 2):   # the same first set is stopped twice, its default number of turns
            self.calls.clear()
            st = self.run_once(free=2000, stops={"Projects": STOPPED})
            self.assertEqual([w for w, step in self.steps() if step == "copy"], ["Projects"])
            self.assertEqual(st["personal"]["sets"][0]["slice_hits"], n)
        self.calls.clear()
        st = self.run_once(stops={"Projects": STOPPED})
        self.assertEqual([w for w, step in self.steps() if step == "copy"], ["Documents", "Music/Liked", "Projects"])
        self.assertEqual(st["personal"]["copied_paths"], ["Documents", "Music/Liked"])
        st = self.run_once()
        self.assertNotIn("slice_hits", st["personal"]["sets"][0])

    def test_a_plan_stopped_by_the_laptop_has_used_a_turn_too(self):
        def stopped_plan(args, handle, used_cfg):
            handle.write(STOPPED[1])
            return SimpleNamespace(returncode=75)
        rec = {"name": "Projects", "paths": ["Projects"], "state": ""}
        with patch.object(M, "remote_free_gb", return_value=2000.0), patch.object(M, "guarded_copy", stopped_plan):
            M.copy_pass(dict(self.cfg), rec, lambda: None, 100, False, {}, sources=["Projects"])
        self.assertEqual((rec["state"], rec["slice_hits"]), (M.STOPPED, 1))

    def test_a_shared_laptop_copies_its_smallest_unfinished_sets_first(self):
        self.can_measure = True
        with patch.object(M, "idle_allowed", return_value=True):
            st = self.run_once(free=2000, full=False, require_idle=True, stops={"Documents": STOPPED})
            self.assertEqual([w for w, step in self.steps() if step == "copy"], ["Music/Liked", "Documents"])
            self.assertEqual({s["name"]: s["whole_bytes"] // GB for s in st["personal"]["sets"]},
                             {"Projects": 400, "Documents": 20, "Music": 10})
            self.assertEqual([s["name"] for s in st["personal"]["sets"]], ["Projects", "Documents", "Music"])
            # The sizes are kept: the next short window goes to copying, not to measuring every set again.
            self.measured.clear(), self.calls.clear()
            self.run_once(full=False, require_idle=True, stops={"Documents": STOPPED})
            self.assertEqual((self.measured, [w for w, step in self.steps() if step == "copy"]),
                             (["Documents"], ["Documents"]))

    def test_a_set_that_cannot_be_measured_goes_last_and_is_not_measured_every_time(self):
        cfg = dict(self.cfg, require_idle=True)
        sets = [{"name": "A", "paths": ["Documents"], "state": "waiting for space: x"},
                {"name": "B", "paths": ["Notes"], "whole_bytes": 5}]
        with patch.object(M, "guarded_copy", return_value=SimpleNamespace(returncode=23)) as measure:
            for now in (10**9, 10**9 + 3600):
                self.assertTrue(M.size_sets(cfg, sets, lambda: None, now, {"lines": []}))
                self.assertEqual((measure.call_count, sets[0]["state"]), (1, "waiting for space: x"))
            self.assertTrue(M.size_sets(cfg, sets, lambda: None, 10**9 + 8 * 86400, {"lines": []}))
            self.assertEqual(measure.call_count, 2)
        self.assertEqual([s["name"] for s in M.order_personal_todo(sets, cfg)], ["B", "A"])

    def test_a_shared_laptop_picked_up_while_sets_are_measured_starts_no_copy(self):
        with patch.object(M, "idle_allowed", return_value=True):
            st = self.run_once(free=2000, full=False, require_idle=True, stops={"measure": STOPPED})
        self.assertEqual((self.steps(), self.measured), ([], ["Projects"]))
        self.assertEqual(set(self.states(st).values()), {M.STOPPED})
        for rec in st["personal"]["sets"]:   # no set had its turn, and none is put off as unmeasurable
            self.assertFalse({"slice_hits", "measured_epoch"} & set(rec))

    def test_a_laptop_of_ones_own_keeps_the_files_order_and_measures_nothing_ahead(self):
        self.can_measure = True
        self.run_once(free=2000, full=False, stops={"Projects": STOPPED})
        self.assertEqual((self.measured, self.steps()), (["Projects"], [("Projects", "copy")]))

    def test_a_set_that_did_not_fit_is_not_planned_again_soon_and_the_others_still_are(self):
        st = self.run_once(free=50)
        self.assertTrue(all(state.startswith("waiting for space") for state in self.states(st).values()))
        self.assertEqual(self.steps(), [("Projects", "plan"), ("Documents", "plan"), ("Music/Liked", "plan")])
        self.calls.clear()
        st = self.run_once(free=65)   # room for Documents now (62), which leaves 45: not for Music (51)
        self.assertEqual(self.steps(), [("Documents", "plan"), ("Documents", "copy")])
        self.assertEqual(self.states(st)["Documents"], "ok")
        self.assertIn("recent plan needs 480.0 GB", self.states(st)["Projects"])
        self.assertAlmostEqual(st["personal"]["sets"][0]["shortfall_gb"], 415.0)
        self.assertIn("45.0 GB free, recent plan needs 51.0 GB", self.states(st)["Music"])
        # A plan older than the cache is made again, for that set only.
        doc = json.loads((self.state / "status.json").read_text())
        doc["personal"]["sets"][0]["attempt_epoch"] -= 7 * 3600
        (self.state / "status.json").write_text(json.dumps(doc))
        self.calls.clear()
        self.run_once()
        self.assertEqual(self.steps(), [("Projects", "plan")])

    def test_no_set_is_gated_by_the_first_seed_figure_and_the_reserve_still_holds(self):
        st = self.run_once(free=100)
        self.assertIn("first pass needs 850", st["state"])
        copy = next(args for which, step, args, _ in self.calls if (which, step) == ("Documents", "copy"))
        self.assertIn(str(int(62.0 * 1e9 / 1024)), copy[copy.index("--rsync-path") + 1])   # the hub rechecks that set's figure
        (self.state / "status.json").unlink()
        self.calls.clear()
        low = self.run_once(free=30)
        self.assertEqual(set(self.states(low).values()), {"skipped: 30 GB free at the destination (floor 40)"})
        self.assertEqual(self.steps(), [])

    def test_a_set_is_copied_to_the_same_place_in_the_same_tree_with_its_own_logs_left_out(self):
        state = self.home / ".local/state/home-mirror"
        with patch.object(M, "STATE", state):
            self.run_once(free=100)
        args = next(args for which, step, args, _ in self.calls if (which, step) == ("Music/Liked", "copy"))
        self.assertEqual(args[-2:], [f"{self.home}/./Music/Liked", "hub:/Volumes/D/laptop-home/"])
        self.assertIn("--relative", args)
        self.assertNotIn(f"{self.home}/", args)   # never the whole home
        self.assertEqual(args[args.index("--exclude-from") + 1], str(state / "exclude.txt"))
        self.assertIn("disk-slot --label home-mirror", args[args.index("--rsync-path") + 1])
        excludes = (state / "exclude.txt").read_text().splitlines()
        self.assertEqual(excludes, ["/Library/Caches/", "/Pictures/Old/", "/.local/state/home-mirror/personal/"])
        self.assertEqual(sorted(p.name for p in (state / "personal").iterdir()),
                         ["documents.plan.log", "documents.rsync.log", "music.plan.log", "music.rsync.log",
                          "projects.plan.log"])
        whole = M.rsync_args(self.cfg, Path("/tmp/ex"), "stamp")
        self.assertEqual(whole[-2:], [f"{self.home}/", "hub:/Volumes/D/laptop-home/"])
        self.assertNotIn("--relative", whole)
        # Evicted iCloud files: hidden from the sender and protected on the hub, ahead of the excludes,
        # so --delete-excluded never removes the mirror's real copy once macOS evicts the local one.
        keep = state / "dataless-keep.txt"
        self.assertTrue(keep.exists())
        self.assertLess(args.index(f"--filter=merge {keep}"), args.index("--exclude-from"))

    def test_a_set_is_given_only_the_placeholders_inside_it(self):
        """1 Jan 2027: 179,000 rules for 60,000 evicted files, none in the set. Its plan used one core for over half an
        hour, 0.7 ms for each file, while it held the hub's drive and read nothing from it."""
        evicted = ["Documents/a[1].pdf", "Documents/Scans/b.pdf", "Documents 2/c.pdf", "Music/Liked/Cafe\u0301.m4a", "Desktop/d.png"]
        given = {}

        def keep_rules(cfg, exclude_file, sources, log):
            given[",".join(sources)] = [f.read_text().splitlines() for f in (exclude_file, M.dataless_filter(exclude_file))]
            log.write_text("")
            return {}

        with patch.object(M, "dataless", return_value=evicted), patch.object(M, "whole_stats", side_effect=keep_rules):
            self.run_once(free=2000)
        own = ["/Library/Caches/", "/Pictures/Old/"]
        self.assertEqual(given["Projects"], [own, []])
        inside = ["/Documents/a\\[1\\].pdf", "/Documents/Scans/b.pdf"]
        self.assertEqual(given["Documents"], [own + inside, [f"{r} {p}" for p in inside for r in "HP"]])
        self.assertEqual(given["Music/Liked"][0], own + ["/Music/Liked/Cafe\u0301.m4a"])
        narrow = str(self.state / "personal/rules/exclude.txt")
        used = {(which, step): args[args.index("--exclude-from") + 1] for which, step, args, _ in self.calls}
        self.assertEqual({used[(s, step)] for s in ("Projects", "Documents") for step in ("plan", "copy")}, {narrow})
        # The whole-home copy has every rule, and so has the file the Drive backup reads.
        self.assertEqual(used[("full", "copy")], str(self.state / "exclude.txt"))
        self.assertEqual((self.state / "exclude.txt").read_text().splitlines(), own + [M.rsync_pattern(p) for p in evicted])
        # A batch has the rules of all its sets, and a name written in another way than on the disk still counts.
        shared = {"lines": own, "placeholders": evicted}
        rules = M.rules_for(self.state / "exclude.txt", ["documents/scans", "Music/Liked/Caf\u00e9.m4a"], shared)
        self.assertEqual(rules.read_text().splitlines(), own + ["/Documents/Scans/b.pdf", "/Music/Liked/Cafe\u0301.m4a"])
        # Nothing is evicted: the run's own list serves.
        self.assertEqual(M.rules_for(Path("/x"), ["Documents"], {"lines": own, "placeholders": []}), Path("/x"))

    @unittest.skipUnless(os.path.isfile(M.RSYNC), "requires modern rsync")
    def test_the_hub_keeps_its_copy_of_an_evicted_file_with_the_short_rules(self):
        hub = Path(self.tmp.name) / "hub"
        (hub / "Documents").mkdir(parents=True)
        for name in ("evicted [1].pdf", "deleted.pdf"):
            (hub / "Documents" / name).write_text("the real copy")
        (self.home / "Documents/evicted [1].pdf").write_text("placeholder")
        (self.home / "Documents/new.pdf").write_text("new")
        rules = M.rules_for(self.state / "exclude.txt", ["Documents"],
                            {"lines": [], "placeholders": ["Documents/evicted [1].pdf", "Desktop/other.pdf"]})
        subprocess.run([M.RSYNC, "-a", "--delete", "--delete-excluded", *M.selection_args(rules), "--relative",
                        f"{self.home}/./Documents", f"{hub}/"], check=True, capture_output=True)
        self.assertEqual({p.name: p.read_text() for p in (hub / "Documents").iterdir()},
                         {"evicted [1].pdf": "the real copy", "new.pdf": "new"})
        self.assertNotIn("Desktop", M.dataless_filter(rules).read_text())

    def test_the_list_comes_from_placement_and_a_new_personal_data_set_is_covered(self):
        got = M.personal_sets(self.cfg)
        self.assertEqual(got["sets"], [{"name": "Projects", "paths": ["Projects"]},   # not Games: it can be had again
                                       {"name": "Documents", "paths": ["Documents"]},
                                       {"name": "Music", "paths": ["Music/Liked"]}])
        self.assertEqual({(s["path"], s["why"]) for s in got["skipped"]},
                         {("Music/Gone", "not on this Mac"), ("Pictures/Old", "excluded in home-mirror.json")})
        (self.home / "Notes").mkdir()
        (self.home / "Documents/Scans").mkdir()
        self.placement.write_text(PLACEMENT + '\n[[dataset]]\nname = "New"\nclass = "personal-unique"\n'
                                  'paths = ["Notes", "Notes/Old", "Documents/Scans", "/elsewhere/archive"]\n')
        (self.home / "Notes/Old").mkdir()
        got = M.personal_sets(self.cfg)
        self.assertEqual(got["sets"][-1], {"name": "New", "paths": ["Documents/Scans", "Notes"]})   # Notes/Old rides with Notes
        self.assertIn(("/elsewhere/archive", "outside this home"), {(s["path"], s["why"]) for s in got["skipped"]})
        st = self.run_once(free=2000)
        self.assertEqual((st["personal"]["sets_total"], self.states(st)["New"]), (4, "ok"))
        # One row per copy: Scans is inside Documents, which is copied too.
        self.assertEqual(st["personal"]["copied_paths"], ["Documents", "Music/Liked", "Notes", "Projects"])

    def test_a_set_with_its_copies_elsewhere_can_be_left_out_by_name_with_the_reason(self):
        """1 Jan 2027: the hub's own 92 GB of agent files, in both clouds, had never finished on the slow drive in nine days."""
        got = M.personal_sets(dict(self.cfg, leave_out={"Projects": "in both clouds", "Music": "elsewhere", "Not a set": "x"}))
        self.assertEqual([row["name"] for row in got["sets"]], ["Documents"])
        self.assertEqual({(s["path"], s["dataset"], s["why"]) for s in got["skipped"] if s["dataset"] != "Documents"},
                         {("Projects", "Projects", "left out: in both clouds"), ("Music/Liked", "Music", "left out: elsewhere"),
                          ("Music/Gone", "Music", "left out: elsewhere"), ("Pictures/Old", "Old phone", "excluded in home-mirror.json")})

    def test_a_left_out_set_is_not_copied_by_the_full_pass_either_and_the_drive_backup_still_sends_it(self):
        """1 Jan 2027: an exclude for a set that is safe in two clouds would have ended its upload to one of them,
        since that upload reads exclude.txt, and moved the hub's copy to -versions, file by file on the slow drive."""
        st = self.run_once(free=2000, leave_out={"Projects": "in both clouds"})
        self.assertNotIn("Projects", [which for which, _ in self.steps()])
        self.assertEqual(self.steps()[-1], ("full", "copy"))
        self.assertNotIn("Projects", (self.state / "exclude.txt").read_text())
        self.assertEqual((self.state / "dataless-keep.txt").read_text().splitlines(), ["H /Projects", "P /Projects"])
        self.assertEqual((self.state / "personal/rules/dataless-keep.txt").read_text(), "")   # the other sets need no such rule
        self.assertEqual((st["left_out"], st["personal"]["left_out"]), (["Projects"], ["Projects"]))
        # No row says the hub holds it, not even after it is wanted again and before a pass has copied it.
        for status in (st, dict(st, personal=dict(st["personal"], left_out=[]))):
            rows = M.replica_rows(dict(self.cfg, offsite={}), status, ["Documents", "Music", "Projects"])
            self.assertEqual({r["path"] for r in rows}, {"Documents", "Music"})
        # placement.toml cannot be read: the full pass must not take the set for an ordinary folder.
        self.calls.clear()
        self.placement.write_text("[[dataset]\nname = broken")
        st = self.run_once(free=2000, force=True, leave_out={"Projects": "in both clouds"})
        self.assertTrue(st["state"].startswith("failed: leave_out"), st["state"])
        self.assertEqual(self.steps(), [])

    def test_a_set_inside_a_left_out_one_is_copied_and_a_left_out_one_inside_a_set_is_not(self):
        shared = {"lines": ["/x/"], "placeholders": [], "left_out": ["Projects", "Music/Liked/Live"]}
        rules = M.rules_for(self.state / "exclude.txt", ["Projects/One", "Music/Liked"], shared)
        self.assertEqual(M.dataless_filter(rules).read_text().splitlines(), ["H /Music/Liked/Live", "P /Music/Liked/Live"])
        self.assertEqual(rules.read_text(), "/x/\n")
        rules = M.rules_for(self.state / "exclude.txt", ["Projects"], shared)   # named by a second set: that one wants it
        self.assertEqual(M.dataless_filter(rules).read_text(), "")

    @unittest.skipUnless(os.path.isfile(M.RSYNC), "requires modern rsync")
    def test_the_hub_keeps_what_it_has_of_a_left_out_set(self):
        hub = Path(self.tmp.name) / "hub"
        for name in ("Pictures/Lib [1]/db", "Pictures/gone.jpg"):
            (hub / name).parent.mkdir(parents=True, exist_ok=True)
            (hub / name).write_text("the hub's")
        for name in ("Pictures/Lib [1]/db", "Pictures/Lib [1]/new", "Pictures/kept.jpg"):
            (self.home / name).parent.mkdir(parents=True, exist_ok=True)
            (self.home / name).write_text("the laptop's")
        self.state.mkdir(exist_ok=True)
        rules = self.state / "exclude.txt"
        M.write_rules(rules, [], [], ["Pictures/Lib [1]"])
        subprocess.run([M.RSYNC, "-a", "--delete", "--delete-excluded", "--backup", f"--backup-dir={hub}-versions/1",
                        *M.selection_args(rules), f"{self.home}/", f"{hub}/"], check=True, capture_output=True)
        found = {str(p.relative_to(hub)): p.read_text() for p in (hub / "Pictures").rglob("*") if p.is_file()}
        self.assertEqual(found, {"Pictures/Lib [1]/db": "the hub's", "Pictures/kept.jpg": "the laptop's"})
        self.assertEqual([p.name for p in Path(f"{hub}-versions/1").rglob("*") if p.is_file()], ["gone.jpg"])

    def test_an_unreadable_placement_file_is_a_failure_and_a_missing_one_is_no_personal_pass(self):
        self.placement.write_text("[[dataset]\nname = broken")
        st = self.run_once(free=2000)
        self.assertTrue(st["personal"]["state"].startswith("failed: placement.toml"), st["personal"])
        self.assertNotIn("last_success_epoch", st["personal"])
        self.assertEqual((st["state"], self.steps()), ("ok", [("full", "copy")]))   # the full pass is as before
        self.placement.unlink()
        (self.state / "status.json").unlink()
        st = self.run_once(free=2000)
        self.assertTrue(st["personal"]["state"].startswith("not applicable"), st["personal"])
        self.assertEqual(st["state"], "ok")

    def test_placement_datasets_reads_probe_from_outside_repo_root(self):
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        def run_from_root(cmd, **kw):
            return subprocess.run(cmd, cwd="/", env=clean_env, **kw)
        rows = M.placement_datasets(run=run_from_root)
        self.assertIsInstance(rows, list)
        self.assertEqual([r["name"] for r in rows], ["Projects", "Documents", "Music", "Old phone", "Games"])

    def test_a_dry_run_of_the_personal_pass_plans_every_set_and_copies_nothing(self):
        self.to_send["Music/Liked"] = 40
        st = self.run_once(free=100, dry=True, full=False)
        self.assertEqual(self.steps(), [("Projects", "plan"), ("Documents", "plan"), ("Music/Liked", "plan")])
        self.assertEqual(self.states(st), {
            "Projects": "waiting for space: 100.0 GB free, this set needs 480.0 GB including reserve",
            "Documents": "dry run: fits",   # and its 20 GB is counted against the sets after it
            "Music": "waiting for space: 80.0 GB free, this set needs 84.0 GB including reserve"})
        self.assertEqual([s["planned_bytes"] for s in st["personal"]["sets"]], [400 * GB, 20 * GB, 40 * GB])
        self.assertNotIn("state", st)   # the full pass is left alone
        self.assertEqual(self.free, 100.0)
        self.assertFalse((self.state / "status.json").exists())


def sets(**last):
    """Per-set records: name -> (paths, last good copy or None)."""
    return [dict({"name": name, "paths": paths}, **({"last_success_epoch": when, "state": "ok", "total_bytes": 7} if when
                                                    else {"state": "waiting for space: too big"}))
            for name, (paths, when) in last.items()]


class PersonalReplicas(unittest.TestCase):
    CFG = dict(Replicas.CFG, exclude=["/Library/Caches/", "/.claude/tmp/", "/Music/Radio/"])
    PERSONAL = {"total_bytes": 21, "copied_paths": [".claude", "Documents", "Music/Liked"],
                "sets": sets(Agents=([".claude"], 200), Documents=(["Documents"], 200),
                             Music=(["Music/Liked"], 300), Projects=(["Projects"], None))}

    def local(self, rows):
        return [(r["path"], r["pass"]) for r in rows if not r.get("offsite")]

    def offsite(self, rows):
        return [r["path"] for r in rows if r.get("offsite")]

    def test_a_copied_set_is_an_encrypted_copy_and_a_waiting_set_is_none(self):
        rows = M.replica_rows(self.CFG, {"personal": self.PERSONAL}, ["Documents", "Music", "Projects"])
        self.assertEqual(self.local(rows), [(".claude", 200), ("Documents", 200), ("Music/Liked", 300)])
        self.assertTrue(all(r["encrypted"] and r["verified"] and r["bytes"] == 7 for r in rows))
        self.assertEqual(rows[0]["except"], [".claude/tmp"])
        none = dict(self.PERSONAL, sets=sets(Projects=(["Projects"], None)), copied_paths=[])
        self.assertEqual(M.replica_rows(self.CFG, {"personal": none}, ["Projects"]), [])

    def test_a_set_that_held_nothing_is_no_copy_however_much_the_others_held(self):
        # On a Mac whose files are all cloud placeholders a set's copy succeeds and holds no file.
        personal = dict(self.PERSONAL, sets=[dict(s, total_bytes=0) if s["name"] == "Documents" else s
                                             for s in self.PERSONAL["sets"]])
        rows = M.replica_rows(self.CFG, {"personal": personal}, [])
        self.assertEqual([(r["path"], r["bytes"]) for r in rows], [(".claude", 7), ("Music/Liked", 7)])

    def test_a_set_is_not_off_site_until_the_hubs_backup_has_run_after_its_own_copy(self):
        st = {"personal": self.PERSONAL}
        for held in (None, 150):
            self.assertEqual(self.offsite(M.replica_rows(self.CFG, st, [], held_at=held)), [])
        rows = M.replica_rows(self.CFG, st, [], held_at=250)   # after two sets' copies, before the third's
        self.assertEqual(self.offsite(rows), [".claude", "Documents"])
        self.assertTrue(all(r["volume"] == "cloud" for r in rows if r.get("offsite")))
        self.assertEqual(self.offsite(M.replica_rows(self.CFG, st, [], held_at=350)), [".claude", "Documents", "Music/Liked"])

    def test_one_copy_is_one_row_and_a_newer_set_copy_raises_the_off_site_bar(self):
        st = {"last_success_epoch": 100, "total_bytes": 9, "personal": self.PERSONAL}
        asked = []
        def held(since):
            asked.append(since)
            return 150   # the hub's backup ran after the full pass, before the personal copies
        rows = M.replica_rows(self.CFG, st, ["Documents", "Library", "Music"], held_at=held)
        self.assertEqual(self.local(rows), [("Documents", 200), ("Library", 100), ("Music", 300), (".claude", 200)])
        self.assertEqual(self.offsite(rows), ["Library"])
        self.assertEqual(sorted(set(asked)), [100, 200, 300])

    def test_a_copy_inside_a_set_still_to_copy_is_not_counted_as_that_set(self):
        # placement reads a row beneath a data set's path as a copy of the data set.
        personal = {"sets": sets(Projects=(["Projects"], None), Archives=(["Downloads", "Projects/old"], 200),
                                 Documents=(["Documents"], 200), Scans=(["Documents/Scans"], 300))}
        M.summarise(personal, CFG)
        self.assertEqual(personal["copied_paths"], ["Documents", "Downloads"])
        self.assertEqual((personal["sets_total"], personal["sets_copied"], personal["sets_waiting"]), (4, 3, 1))
        self.assertNotIn("last_success_epoch", personal)
        personal["sets"][0].update(last_success_epoch=400, state="ok")
        M.summarise(personal, CFG)
        self.assertEqual(personal["copied_paths"], ["Documents", "Downloads", "Projects"])
        self.assertEqual((personal["state"], personal["last_success_epoch"]), ("ok", 200))   # the oldest set's

    def test_the_hub_is_asked_once_for_each_pass_time(self):
        calls = []
        def run(args, **kw):
            calls.append(args)
            return SimpleNamespace(stdout=json.dumps({"last_start": {"at": 180}, "held": {"Home": 190}}))
        held = M.held_since(self.CFG, run=run)
        self.assertEqual([held(100), held(200), held(100), held(200)], [190, None, 190, None])
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
