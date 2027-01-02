#!/opt/homebrew/opt/python@3.15/bin/python3.15
"""idrive-ingest: which sources mount, what is blanked, when a backup starts, how runs are read.

Each test names a production break: a second copy uploaded (a mask lost), a source read while a
migration still holds its disk, a run started twice a day or never after a source is added, or a
failed run read as a success.
"""
import importlib.machinery
import importlib.util
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load():
    loader = importlib.machinery.SourceFileLoader("idrive_ingest", str(ROOT / "bin/idrive-ingest"))
    spec = importlib.util.spec_from_loader("idrive_ingest", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.GOVERNOR = Path("/nonexistent/bw-governor.json")     # never this Mac's own: its level would decide a test
    return mod


M = load()
# No test asks this Mac's own VM. A cycle under test sees a server that shows everything; ServerShows tests the rest.
ASK_SERVER, M.ask_server = M.ask_server, lambda cfg, since, untils, folders, refused, places, turns={}: {
    "windows": [{"sent": 1, "asked": 1, "shown": 1}] * len(untils), "listed": {}, "indexed": {}}
SHOWN_BY_SERVER = M.shown_by_server


def shows_all(cfg, ledger, *rest):
    for r in (ledger.get("receipts") or {}).values():
        r["listed"] = sum(int((r.get("success") or {}).get(n) or 0) for n in ("present", "backed_up"))
    return SHOWN_BY_SERVER(cfg, ledger, *rest)


M.shown_by_server = shows_all


def cfg(**extra):
    base = {"vm": "v", "image": "img:1", "every_h": 24, "count_from": 0, "vm_mounts": ["/Volumes", "~"],
            "mask_everywhere": [".Spotlight-V100"], "sources": []}
    base.update(extra)
    return base


class Plan(unittest.TestCase):
    def test_masks_only_existing_folders_and_never_climb_out(self):
        dirs = {"/V/A", "/V/A/.Spotlight-V100", "/V/A/Old.sparsebundle"}
        out = M.plan(cfg(sources=[{"name": "A", "path": "/V/A", "mask": ["Old.sparsebundle", "gone", "../etc"]}]),
                     isdir=lambda p: p in dirs)
        self.assertEqual(out[0]["masks"], [".Spotlight-V100", "Old.sparsebundle"])

    def test_a_source_waits_for_its_stamp_and_for_a_busy_process(self):
        sources = [{"name": "T", "path": "/V/T", "after": "/s/done/verify"},
                   {"name": "W", "path": "/V/W", "wait_for": "migrate"}]
        out = M.plan(cfg(sources=sources), isdir=lambda p: True, busy=lambda pat: True, exists=lambda p: False)
        self.assertTrue(out[0]["waiting"].startswith("after"))
        self.assertEqual(out[1]["waiting"], "migrate")
        out = M.plan(cfg(sources=sources), isdir=lambda p: True, busy=lambda pat: False, exists=lambda p: True)
        self.assertEqual([s["waiting"] for s in out], [None, None])

    def test_a_source_still_waiting_is_not_called_missing(self):
        out = M.plan(cfg(sources=[{"name": "X", "path": "/V/X", "after": "/s/done"}]),
                     isdir=lambda p: False, exists=lambda p: False)
        self.assertFalse(out[0]["missing"])
        self.assertTrue(out[0]["waiting"])

    def test_a_missing_volume_is_reported_not_mounted(self):
        out = M.plan(cfg(sources=[{"name": "X", "path": "/V/X"}]), isdir=lambda p: False)
        self.assertTrue(out[0]["missing"])


class SourceCount(unittest.TestCase):
    def test_excluded_directories_are_pruned_without_losing_similar_names(self):
        import subprocess, tempfile, shlex
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            for name in ['.lake/out', 'a/target/debug/out', 'target/debug2/save',
                         'target/debugger', 'node_modules', 'line\nbreak', 'a/.lake2/file']:
                path = Path(tmp, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()

            def execute(config, script, timeout):
                result = subprocess.run(script.replace('/backup', shlex.quote(tmp)), shell=True,
                                        text=True, capture_output=True)
                return result.returncode, result.stdout, result.stderr

            with patch.object(M, 'exec_', side_effect=execute):
                self.assertEqual(M.count_source_files({}), 7)
                self.assertEqual(M.count_source_files(dict(client_excludes=[
                    '.lake/', 'target/debug/', 'node_modules/'])), 5)
        with patch.object(M, 'exec_', side_effect=execute):
            self.assertIsNone(M.count_source_files({}))

    def test_what_find_complains_about(self):
        """GNU find's own words, from a stand-in. 30 Dec 2026 (found by the drives agent): one folder that vanished
        during the listing ended it with 1, so a drive in use could never be counted."""
        import subprocess, tempfile
        absent, shut = 'No such file or directory', 'Permission denied'
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'timeout').write_text('#!/bin/sh\nshift\nexec "$@"\n'); Path(tmp, 'timeout').chmod(0o755)
            def ran(complaints, rc=1, script=None, shell='sh'):
                lines = '\n'.join(f"find: '{p}': {why}" for p, why in complaints)
                Path(tmp, 'find').write_text(f"#!/bin/sh\nprintf 'a\\0b\\0'\ncat >&2 <<'END'\n{lines}\nEND\nexit {rc}\n")
                Path(tmp, 'find').chmod(0o755)
                done = subprocess.run([shell, '-c', script or M.listing({}, 60)], text=True, capture_output=True, env={'PATH': f'{tmp}:/usr/bin:/bin'})
                return done.returncode, done.stdout, done.stderr
            vanished = [('/backup/H/was here', absent), ("/backup/H/it's gone/x", absent)]
            for shell in ('sh', 'bash'):
                self.assertEqual(ran(vanished, shell=shell), (0, 'a\0b\0', ''))
                rc, out, said = ran(vanished + [('/backup/H/private', shut)], shell=shell)
                self.assertEqual((rc, out, said.splitlines()), (1, 'a\0b\0', ['1', "find: '/backup/H/private': Permission denied"]))
            for top in ('/backup', '/backup/H'):             # the drive itself is not there: that is not an empty drive
                self.assertEqual(ran([(top, absent)])[0], 1)
            self.assertEqual(ran(vanished, rc=124)[0], 124)
            self.assertEqual(ran([], rc=2)[0], 2)
            broken = Path(tmp, 'grep'); broken.write_text('#!/bin/sh\nexit 2\n'); broken.chmod(0o755)
            self.assertEqual(ran(vanished)[0::2], (1, '1\n'))     # what cannot be counted is a complaint
            broken.unlink()
            with mock.patch.object(M, 'exec_', side_effect=lambda c, script, timeout: ran(vanished, script=script, shell='bash')), \
                    mock.patch.object(M.sys, 'stderr'):
                self.assertIsNone(M.count_source_files({}))       # the count that proves a folder takes no excuse

    def test_bad_exclusions_never_reduce_the_expected_count(self):
        from unittest.mock import patch
        with patch.object(M, 'exec_') as execute:
            for entry in ['*/', '../', 'foo//', '/abs/', 'a/./', 'file', '', None]:
                self.assertIsNone(M.count_source_files(dict(client_excludes=[entry])))
            execute.assert_not_called()


class Coverage(unittest.TestCase):
    def test_every_volume_is_a_source_inside_one_or_has_a_reason(self):
        c = cfg(sources=[{"name": "A", "path": "/V/A"}, {"name": "T", "path": "/V/T/sub"}],
                not_sources={"/V/R": "system volume"})
        self.assertEqual(M.coverage(c, ["/V/A", "/V/T", "/V/R", "/V/New", ""]), ["/V/New"])

    def test_a_mask_needs_a_reason_unless_it_is_a_shared_default(self):
        c = cfg(sources=[{"name": "A", "path": "/V/A", "mask": ["x", {"path": "y", "why": "copy of z"}, {"path": "w"}]}])
        self.assertEqual(M.unexplained_masks(c), ["A/x", "A/w"])

    def test_mask_objects_are_planned_like_names(self):
        c = cfg(sources=[{"name": "A", "path": "/V/A", "mask": [{"path": "Old.sparsebundle", "why": "image"}]}])
        out = M.plan(c, isdir=lambda p: p in {"/V/A", "/V/A/Old.sparsebundle"})
        self.assertEqual(out[0]["masks"], ["Old.sparsebundle"])

    def test_count_gap(self):
        self.assertEqual(M.count_gap(1000, 990), 0.01)
        self.assertIsNone(M.count_gap(0, 5))


class Container(unittest.TestCase):
    def test_sources_mount_read_only_and_masks_are_tmpfs(self):
        sources = [{"name": "Media Mirror", "path": "/V/Media Mirror", "masks": ["Old.sparsebundle"],
                    "waiting": None, "missing": False}]
        args, spec = M.container_args(cfg(), sources)
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--dns-option"], ["timeout:10", "attempts:5"])
        self.assertIn("type=bind,src=/V/Media Mirror,dst=/backup/Media Mirror,readonly", args)
        self.assertNotIn("/V/Media Mirror:/backup/Media Mirror:ro", args)
        self.assertIn("type=tmpfs,destination=/backup/Media Mirror/Old.sparsebundle,tmpfs-size=1m", args)
        self.assertIn(f"fleet.idrive-ingest.spec={spec}", args)
        self.assertEqual(args[-1], "img:1")

    def test_the_spec_changes_with_the_sources(self):
        one = [{"name": "A", "path": "/a", "masks": []}]
        two = one + [{"name": "B", "path": "/b", "masks": []}]
        self.assertNotEqual(M.spec_hash(cfg(), one), M.spec_hash(cfg(), two))
        self.assertEqual(M.spec_hash(cfg(), one), M.spec_hash(cfg(), list(one)))


class FolderByFolder(unittest.TestCase):
    """31 Dec 2026: macOS keeps Documents, Library/Messages and the like from the VM's program. A run over the whole home
    would have met "Operation not permitted" (no result after a day of upload) or a question on the screen."""

    HOME = {'name': 'home', 'path': '/h', 'mask': [{'path': '.cache', 'why': 'cache'}, {'path': 'Projects/build', 'why': 'x'},
                                                   {'path': 'Library/Caches', 'why': 'cache'}],
            'not_in_idrive': [{'path': 'Library', 'why': 'macOS'}, {'path': 'Documents', 'why': 'macOS'}]}

    def planned(self, tops=('.local', 'Projects'), **extra):
        self.looked, self.skipped = [], []
        def isdir(path):
            self.looked.append(path)
            return True
        def listed(path, skip):
            self.skipped.append((path, set(skip)))
            return list(tops)
        return M.plan(cfg(sources=[dict(self.HOME, **extra)], mask_everywhere=[]), isdir=isdir, tops=listed)

    def test_every_other_folder_is_mounted_by_itself_and_the_left_out_ones_are_never_looked_at(self):
        source, = self.planned()
        self.assertEqual(source['folders'], ['.local', 'Projects'])
        self.assertEqual(source['masks'], ['.cache', 'Projects/build', 'Library', 'Documents'])      # on record as left out
        self.assertFalse([p for p in self.looked if p.startswith(('/h/Library', '/h/Documents'))])
        self.assertEqual(self.skipped, [('/h', {'Library', 'Documents', '.cache', 'Projects/build', 'Library/Caches'})])
        args, _spec = M.container_args(cfg(), [source])
        mounts = [args[i + 1] for i, a in enumerate(args) if a == '--mount']
        self.assertEqual(mounts, ['type=bind,src=/h/.local,dst=/backup/home/.local,readonly',
                                  'type=bind,src=/h/Projects,dst=/backup/home/Projects,readonly',
                                  'type=tmpfs,destination=/backup/home/Projects/build,tmpfs-size=1m'])

    def test_the_real_listing_leaves_out_files_links_and_what_it_must_not_open(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('b', 'a', 'Documents'):
                (Path(tmp) / name).mkdir()
            (Path(tmp) / 'file').write_text('x'); (Path(tmp) / 'link').symlink_to(Path(tmp) / 'Documents')
            with mock.patch.object(M, '_openable', side_effect=lambda p: not p.endswith('Documents') or self.fail('opened')):
                self.assertEqual(M.top_folders(tmp, {'Documents'}), ['a', 'b'])
        self.assertEqual(M.top_folders('/no/such/folder', set()), [])

    def test_a_name_docker_cannot_take_is_left_out_of_the_record_and_named_in_the_morning(self):
        """One such folder must not fail the create for all the others, nor stand in `folders` as sent."""
        odd = ('a,b', 'say "x"', 'two\nlines', 'tab\there')
        source, = self.planned(tops=('.local',) + odd)
        self.assertEqual(source['folders'], ['.local'])
        problems = []
        args, _spec = M.container_args(cfg(), [source], problems)
        self.assertEqual(([a for a in args if a.startswith('type=bind')], problems),
                         (['type=bind,src=/h/.local,dst=/backup/home/.local,readonly'], []))
        c = cfg(sources=[self.HOME, {'name': 'drive', 'path': '/d'}])
        self.assertEqual(M.odd_folders(c, tops=lambda path, skip: ['.local', *odd] if path == '/h' else self.fail(path)),
                         ["home/'a,b'", 'home/\'say "x"\'', "home/'two\\nlines'", "home/'tab\\there'"])
        self.assertIsNotNone(M.mount_comma_problem({'name': 'A', 'path': '/V/A "x"'}))
        self.assertIsNone(M.mount_comma_problem({'name': 'A', 'path': "/V/It's = fine"}))

    def test_nothing_to_mount_is_a_missing_source_not_an_empty_success(self):
        self.assertTrue(self.planned(tops=())[0]['missing'])

    def test_a_new_folder_at_the_top_during_a_run_does_not_spoil_it_but_a_change_of_plan_does(self):
        c = cfg(sources=[self.HOME], mask_everywhere=[])
        before, = self.planned(); after, = self.planned(tops=('.local', 'Projects', 'new'))
        start = {'spec': M.spec_hash(c, [before]), 'source_paths': {'home': {k: before[k] for k in ('path', 'masks', 'folders')}}}
        self.assertNotEqual(M.spec_hash(c, [after]), start['spec'])         # the next run gets a new container
        self.assertEqual(M.spec_as_started(c, [after], start), start['spec'])
        other, = self.planned(not_in_idrive=['Library'])
        self.assertNotEqual(M.spec_as_started(cfg(sources=[dict(self.HOME, not_in_idrive=['Library'])]), [other], start), start['spec'])

    def test_sources_without_the_setting_keep_their_spec(self):
        import hashlib, json
        body = json.dumps(['img:1', [('A', '/a', ['x'])]])
        self.assertEqual(M.spec_hash(cfg(), [{'name': 'A', 'path': '/a', 'masks': ['x']}]), hashlib.sha256(body.encode()).hexdigest()[:16])

    def test_a_folder_inside_the_home_is_its_own_scope_unless_it_is_left_out(self):
        base = cfg(sources=[self.HOME], mask_everywhere=[])
        source, = M.plan(M.priority_config(base, {'paths': ['/h/Projects/a']}), isdir=lambda p: True)
        self.assertNotIn('folders', source)
        self.assertEqual((source['name'], source['masks']), ('home/Projects/a', []))
        for path in ('/h/Documents', '/h/Library/Messages'):
            with self.assertRaises(ValueError):
                M.priority_config(base, {'paths': [path]})
        self.assertIn('not_in_idrive', M.priority_config(base, {'paths': ['/h']})['sources'][0])

    def test_it_names_top_level_folders_with_a_reason(self):
        for bad in ('Library/Messages', '..', ''):
            with self.assertRaises(ValueError):
                M.not_in_idrive({'not_in_idrive': [bad]})
        self.assertEqual(M.unexplained_masks({'sources': [{'name': 'h', 'not_in_idrive': ['Library', {'path': 'Documents', 'why': 'x'}]}]}), ['h/Library'])


class UnmountableMask(unittest.TestCase):
    """21 Nov 2026: after a reboot the VM could not open ~/.Trash; every create failed on that
    tmpfs mask and each tick stopped the VM, so the backup never ran."""

    ERR = ('docker: Error response from daemon: failed to create task for container: container init: '
           'error mounting "tmpfs" to rootfs at "/backup/home/.Trash": create mountpoint for '
           '/backup/home/.Trash mount: openat2 /backup/home/.Trash: operation not permitted')

    def test_reads_the_mask_from_docker_error(self):
        self.assertEqual(M.unmountable_mask(self.ERR), "home/.Trash")

    def test_other_failures_are_not_masks(self):
        self.assertIsNone(M.unmountable_mask('Conflict. The container name "/idrive-ingest" is already in use'))
        self.assertIsNone(M.unmountable_mask(""))
        self.assertIsNone(M.unmountable_mask(None))

    def test_set_aside_mask_leaves_the_container_args(self):
        srcs = [{"name": "home", "path": "/home/u", "masks": [".Trash", ".cache"]},
                {"name": "drive", "path": "/mnt/drive", "masks": [".Trash"]}]
        M.drop_masks(srcs, {"home/.Trash"})
        joined = " ".join(M.container_args(cfg(), srcs)[0])
        self.assertNotIn("destination=/backup/home/.Trash,", joined)
        self.assertIn("destination=/backup/home/.cache,", joined)
        self.assertIn("destination=/backup/drive/.Trash,", joined)   # only that source's mask goes


class Runs(unittest.TestCase):
    def test_runs_newest_first_with_counts(self):
        logs = {"1794707038_Success_Manual": "Files considered for backup : 3\nFiles already present in your account : 3\n",
                "1794708000_Failure_Scheduled": "Files failed to backup : 7\n"}
        rows = M.parse_runs(["junk.txt", *logs], logs.get)
        self.assertEqual([r["status"] for r in rows], ["Failure", "Success"])
        self.assertEqual(rows[0]["failed"], 7)
        self.assertEqual(rows[1]["present"], 3)

    def test_progress_reads_the_last_redraw(self):
        tail = "\x1b[JBackup scan progress\r\nTotal Files Scanned : 10\r\n\x1b8Total Files Scanned : 359300\r\n"
        self.assertEqual(M.parse_progress(tail), {"scanned": 359300})

    def test_run_progress_sums_the_workers_not_one_files_percent(self):
        w = "Full Backup\n459.53 MB\n{}\n1000\n345.1\n/backup/A/x.mp4\n396\n82%\n"
        text = "\n==\n".join([w.format(100), w.format(150), ""])
        self.assertEqual(M.parse_workers(text), {"sent_bytes": 250, "total_bytes": 1000, "percent": 25.0})
        self.assertIsNone(M.parse_workers(""))

    def test_bytes_count_while_the_client_still_works_out_the_total(self):
        # 30 Dec 2026, a 4-million-file run that lists and sends at the same time: with no count, the stall check saw a
        # run that had sent nothing for 34 hours, and one bad minute of the disk would have stopped it.
        text = "Incremental Backup\n1.30 GB\n14934177503\nCalculating...\n281620.48\n/backup/A/x.jsonl\n884996788\n63%\n"
        self.assertEqual(M.parse_workers(text + "\n==\n" + text), {"sent_bytes": 2 * 14934177503})
        self.assertIsNone(M.parse_workers("Full Backup\n1 KB\nCalculating...\nCalculating...\n"))
        ledger = {'moved': {'mark': [100, None], 'at': 1}}
        seen = {'running': True, 'last_start': {'at': 100}, 'progress': M.parse_workers(text)}
        self.assertEqual(M.seconds_without_progress(ledger, seen, 9000), 0)


class Held(unittest.TestCase):
    def test_a_success_holds_the_sources_of_its_own_start_only(self):
        start = {"at": 1000, "sources": ["A", "B"]}
        self.assertEqual(M.holds({}, {"epoch": 1004, "failed": 0}, start), {"A": 1004, "B": 1004})
        self.assertEqual(M.holds({"A": 5}, None, start), {"A": 5})
        self.assertEqual(M.holds({}, {"epoch": 1004, "failed": 1}, start), {})
        self.assertEqual(M.holds({}, {"epoch": 1004}, start), {})
        later = {"at": 9000, "sources": ["A", "B", "New"]}
        self.assertEqual(M.holds({"A": 1004}, {"epoch": 1004, "failed": 0}, later), {"A": 1004},
                         "an older success says nothing about a source added since")

    def test_a_skipped_source_is_not_credited(self):
        start = {"at": 1000, "sources": ["A", "B"]}
        success = {"epoch": 1004, "failed": 0}
        self.assertEqual(M.holds({}, success, start, skip=["B"]), {"A": 1004})
        self.assertEqual(M.holds({"B": 4}, success, start, skip=["A", "B"]), {"B": 4})


class Due(unittest.TestCase):
    NOW = 1_800_000_000

    def test_daily_and_after_a_source_change(self):
        fresh = {"epoch": self.NOW - 3600}
        self.assertTrue(M.due(self.NOW, None, 24, "s1", {}, False))
        self.assertFalse(M.due(self.NOW, fresh, 24, "s1", {"spec": "s1"}, False))
        self.assertTrue(M.due(self.NOW, {"epoch": self.NOW - 25 * 3600}, 24, "s1", {"spec": "s1"}, False))
        self.assertTrue(M.due(self.NOW, fresh, 24, "s2", {"spec": "s1"}, False))
        self.assertFalse(M.due(self.NOW, None, 24, "s1", {}, True), "never twice within the hour")

    def test_unavailable_process_check_is_not_an_idle_client(self):
        from unittest.mock import patch
        with patch.object(M,'exec_',return_value=(127,'','unavailable')):
            with self.assertRaises(RuntimeError):M.backup_age({})
        with patch.object(M,'exec_',return_value=(0,'','')):
            self.assertIsNone(M.backup_age({}))
        with patch.object(M,'exec_',return_value=(0,'12\n34\n','')):
            self.assertEqual(M.backup_age({}),34)

    def test_completed_scope_can_handoff_without_retry_cooldown(self):
        start={"at":self.NOW-300,"spec":"first"}
        success={"epoch":self.NOW-299,"status":"Success","failed":0}
        self.assertTrue(M.due(self.NOW,success,0,"second",start,True))
        self.assertFalse(M.due(self.NOW,success,0,"first",start,True))
        self.assertFalse(M.due(self.NOW,dict(success,failed=1),0,"second",start,True))
        self.assertFalse(M.due(self.NOW,dict(success,epoch=self.NOW-1000),0,"second",start,True))


class PartialSuccess(unittest.TestCase):
    """19 Nov 2026: a laptop's only backup finished as "Success*" (380,088 of 380,093 files already in
    IDrive; 4 over-long Apple News cache names and a Chrome "Icon\\r" failed). The tick could not read
    the status, wrote no receipt, and moved the queue on as though the run had vanished."""
    LOG = ("[ERROR REPORT]\n--------------\n"
           "[Wed Nov 18 23:08:08 2026] [FAILED] [/backup/V/lap2/Library/Containers/com.apple.news/Data/Library/Caches/News/"
           "CachedImages/:P:1:Aex:imgfile-(253.0)-Optional(radius=10.0, corners=[topLeft, topRight], continuous=true)-nil--<request-data>]"
           " Reason : file name too long.\n"
           "[Wed Nov 18 23:08:08 2026] [FAILED] [/backup/V/lap2/Applications/Chrome Apps.localized/Icon\r]\n\n\n"
           "[SUMMARY:] \n---------\nFiles considered for backup : 10\n"
           "Files backed up now : 0 [Added(0) / modified(0)] [Size of backed up files: 0 bytes]\n"
           "Files already present in your account : 8\nFiles failed to backup : 2\n")
    ACCEPT = [r"/Library/Containers/com\.apple\.news/Data/Library/Caches/", r"/Icon\r$"]

    def rows(self):
        return M.parse_runs(["1795042762_Success*_Manual"], {"1795042762_Success*_Manual": self.LOG}.get)

    def test_partial_success_is_read_with_its_failed_files(self):
        row = self.rows()[0]
        self.assertEqual((row["status"], row["failed"], row["present"]), ("Success*", 2, 8))
        self.assertTrue(row["failures"][0]["path"].endswith("<request-data>"))
        self.assertEqual((row["failures"][0]["reason"], row["failed_named"]), ("file name too long.", 2))
        self.assertEqual(row["failures"][1]["path"], "/backup/V/lap2/Applications/Chrome Apps.localized/Icon\r")

    def test_accepted_only_when_every_failure_matches(self):
        row = self.rows()[0]
        ok = M.accepted(row, self.ACCEPT)
        self.assertEqual((ok["status"], ok["failed"], len(ok["accepted_failures"])), ("Success", 0, 2))
        self.assertIsNone(M.accepted(row, self.ACCEPT[:1]))      # the Icon file is not covered
        self.assertIsNone(M.accepted(row, []))                    # nothing accepted by default
        self.assertIsNone(M.accepted(dict(row, failed=3), self.ACCEPT))  # a failure the log did not name

    def test_permission_denied_entries_do_not_swallow_icon_failure(self):
        """23 Nov 2026: hub-home ended Success* with 1 failed file (Icon\\r) followed by hundreds of
        ']. Reason: Permission denied' lines (not counted in 'Files failed to backup'). re.S gobbled
        those lines into a second bogus failure so accepted() rejected the run and looped."""
        log = ("[ERROR REPORT]\n--------------\n"
               "[Sun Nov 22 23:14:37 2026] [FAILED] [/backup/hub-home/Applications/Chrome Apps.localized/Icon\r]\n"
               "[Sun Nov 22 23:13:19 2026] [FAILED] [/backup/hub-home/.lock]. Reason: Permission denied\n"
               "[Sun Nov 22 23:13:22 2026] [FAILED] [/backup/hub-home/Library/Containers/x/.meta.plist]. Reason: Permission denied\n\n"
               "[INFORMATION]\n-------------\n"
               "[Sun Nov 22 23:13:19 2026] [INFORMATION] [/backup/hub-home/.lock]. Reason: Permission denied\n\n"
               "[SUMMARY:] \n---------\nFiles considered for backup : 10\n"
               "Files backed up now : 1 [Added(1) / modified(0)] [Size of backed up files: 1 KB]\n"
               "Files already present in your account : 8\nFiles failed to backup : 1\n")
        row = M.parse_runs(["1795388640_Success*_Manual"], {"1795388640_Success*_Manual": log}.get)[0]
        self.assertEqual(len(row["failures"]), 1)
        self.assertEqual(row["failures"][0]["path"], "/backup/hub-home/Applications/Chrome Apps.localized/Icon\r")
        ok = M.accepted(row, self.ACCEPT)
        self.assertEqual((ok["status"], ok["failed"], len(ok["accepted_failures"])), ("Success", 0, 1))

    def test_accepted_failures_complete_the_file_count(self):
        import tempfile, json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'data/lap2').mkdir(parents=True); state = root / 'state'; state.mkdir()
            base = cfg(sources=[{'name': 'A', 'path': str(root / 'data')}],
                       priority_batches=[{'name': 'lap2', 'paths': [str(root / 'data/lap2')]}])
            phase = M.priority_config(base, base['priority_batches'][0]); sources = M.plan(phase)
            signature = M.spec_hash(phase, sources)
            start = {'at': 100, 'spec': signature, 'sources': [sources[0]['name']],
                     'source_paths': {sources[0]['name']: {'path': sources[0]['path'], 'masks': []}}}
            success = M.accepted(self.rows()[0], self.ACCEPT); success['epoch'] = 110
            observed = {'running': False, 'last_start': start, 'last_success': success, 'last': success, 'spec': signature}
            (state / 'cycle.json').write_text(json.dumps({'phase': 'lap2', 'phase_config': phase, 'receipts': {}}))
            with patch.object(M, 'STATE', state), patch.object(M.time, 'time', return_value=100000), \
                    patch.object(M, 'tick', side_effect=[observed, {'running': True}]), \
                    patch.object(M, 'exec_', return_value=(0, '10', '')):
                result = M.cycle(base)
            receipt = result['cycle']['receipts']['lap2']
            self.assertEqual(len(receipt['success']['accepted_failures']), 2)
            self.assertEqual(result['cycle']['phase'], 'bulk')
            self.assertEqual({p.name for p in state.iterdir()}, {'cycle.json', 'status.json'})   # no copy unless asked

    def test_the_ledger_is_copied_to_a_folder_the_backups_take_and_the_login_is_not(self):
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            state, to = Path(tmp) / 'state', Path(tmp) / 'copies/ledger'
            state.mkdir()
            for name in ('cycle.json', 'priority-requests.json', 'login-backup.tar'):
                (state / name).write_text(name)
            with patch.object(M, 'STATE', state):
                M.copy_ledger(cfg())
                self.assertFalse(to.exists())
                M.copy_ledger(cfg(ledger_copy=str(to)))
                (state / 'cycle.json').write_text('newer')
                M.copy_ledger(cfg(ledger_copy=str(to)))
                self.assertEqual({p.name: p.read_text() for p in to.iterdir()},
                                 {'cycle.json': 'newer', 'priority-requests.json': 'priority-requests.json'})
                M.copy_ledger(cfg(ledger_copy=str(state / 'cycle.json/x')))   # no folder can be made there: only a line in the log


class RequestOrder(unittest.TestCase):
    ROOT = Path('/srv/vault')

    def base(self, **extra):
        return cfg(sources=[{'name': 'V', 'path': str(self.ROOT)}],
                   priority_batches=[{'name': 'all', 'paths': [str(self.ROOT)]}],
                   scope_verified_requests=True, **extra)

    def requests(self):
        r = self.ROOT
        return {str(r / 'laptop-backup'): 100, str(r / 'hub-data'): 100, str(r / 'lap2-backup/IGT'): 200}

    def test_oldest_request_first_by_default(self):
        c = self.base(); c['_priority_requests'] = self.requests()
        _name, scoped = M.cycle_choice(c, {'receipts': {}}, 1000)
        self.assertEqual(scoped['sources'][0]['path'], str(self.ROOT / 'laptop-backup'))

    def test_request_order_puts_the_only_copy_first(self):
        c = self.base(request_order=[str(self.ROOT / 'lap2-backup')]); c['_priority_requests'] = self.requests()
        _name, scoped = M.cycle_choice(c, {'receipts': {}}, 1000)
        self.assertEqual(scoped['sources'][0]['path'], str(self.ROOT / 'lap2-backup/IGT'))

    def test_a_folder_whose_run_failed_goes_behind_those_not_tried_yet(self):
        def scope(name):
            return 'verified-offload-' + M.hashlib.sha256(str(self.ROOT / name).encode()).hexdigest()[:16]
        c = self.base(); c['_priority_requests'] = self.requests()
        ledger = {'receipts': {}, 'attempts': {scope('laptop-backup'): [300]}}
        order = []
        for at in range(1000, 1006):        # every run ends without a receipt: each has its turn before any has a second
            name, scoped = M.cycle_choice(c, ledger, at)
            order.append(scoped['sources'][0]['path'].split('/vault/')[1])
            ledger['attempts'].setdefault(name, []).append(at)
        self.assertEqual(order, ['hub-data', 'lap2-backup/IGT', 'laptop-backup', 'hub-data', 'lap2-backup/IGT', 'laptop-backup'])
        c['request_order'] = [str(self.ROOT / 'laptop-backup')]     # asked for by name: first, failed or not
        self.assertEqual(M.cycle_choice(c, ledger, 2000)[0], scope('laptop-backup'))

    def test_scope_set_aside_lets_the_next_one_run_until_requested_again(self):
        c = self.base(request_order=[str(self.ROOT / 'lap2-backup')]); c['_priority_requests'] = self.requests()
        lap2_id = 'verified-offload-' + M.hashlib.sha256(str(self.ROOT / 'lap2-backup/IGT').encode()).hexdigest()[:16]
        ledger = {'receipts': {}, 'gave_up': {lap2_id: 500}}
        self.assertEqual(M.cycle_choice(c, ledger, 1000)[1]['sources'][0]['path'], str(self.ROOT / 'laptop-backup'))
        c['_priority_requests'][str(self.ROOT / 'lap2-backup/IGT')] = 600   # verified again after setting aside
        self.assertEqual(M.cycle_choice(c, ledger, 1000)[0], lap2_id)
        c['_priority_requests'][str(self.ROOT / 'lap2-backup/IGT')] = 200
        self.assertEqual(M.cycle_choice(c, ledger, 500 + M.GIVE_UP_FOR_S)[0], lap2_id)  # a day later it is tried again


class Retry(unittest.TestCase):
    def test_priority_run_without_receipt_is_retried_then_set_aside(self):
        import tempfile, json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'data/lap2').mkdir(parents=True); state = root / 'state'; state.mkdir()
            base = cfg(sources=[{'name': 'A', 'path': str(root / 'data')}],
                       priority_batches=[{'name': 'lap2', 'paths': [str(root / 'data/lap2')]}])
            phase = M.priority_config(base, base['priority_batches'][0]); sources = M.plan(phase)
            signature = M.spec_hash(phase, sources)
            (state / 'cycle.json').write_text(json.dumps({'phase': 'lap2', 'phase_config': phase, 'receipts': {}}))
            phases = []
            for at in (100, 5000, 9000):
                start = {'at': at, 'spec': signature, 'sources': [sources[0]['name']],
                         'source_paths': {sources[0]['name']: {'path': sources[0]['path'], 'masks': []}}}
                last = {'epoch': at + 10, 'status': 'Failure', 'failed': 1}
                observed = {'running': False, 'last_start': start, 'last_success': None, 'last': last, 'spec': signature}
                with patch.object(M, 'STATE', state), patch.object(M.time, 'time', return_value=at + 60), \
                        patch.object(M, 'tick', side_effect=[observed, {'running': True}]):
                    result = M.cycle(base)
                phases.append(result['cycle']['phase'])
            self.assertEqual(phases, ['lap2', 'lap2', 'bulk'])
            self.assertTrue(any('set aside' in p for p in result['problems']))


class StuckDrive(unittest.TestCase):
    """22 Dec 2026: the VM hung opening one USB drive, so no run ever started and none was counted. The queue waited on
    that drive for good, and folders on the Mac's own disk were not backed up either."""
    A, B = '/Volumes/Alpha/games', '/Volumes/Beta/tars'
    NOT_UP = {'container': False, 'running': False, 'problems': ['container not running']}

    def base(self):
        return cfg(sources=[{'name': 'Alpha', 'path': '/Volumes/Alpha'}, {'name': 'Beta', 'path': '/Volumes/Beta'},
                            {'name': 'own', 'path': '/srv/own'}],
                   priority_batches=[{'name': 'own', 'paths': ['/srv/own']}, {'name': 'beta', 'paths': ['/Volumes/Beta']}],
                   scope_verified_requests=True, request_order=[self.A])

    def passes(self, *steps):
        """Run one cycle per (time, what the tick reported). Returns the folders tried and the last status."""
        import tempfile, json, copy
        from unittest.mock import patch
        tried = []
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'priority-requests.json').write_text(json.dumps({self.A: 100, self.B: 100}))
            for now, outcome in steps:
                with patch.object(M, 'STATE', state), patch.object(M.time, 'time', return_value=now), \
                        patch.object(M, 'plan', return_value=[]), \
                        patch.object(M, 'tick', side_effect=[{}, copy.deepcopy(outcome)]) as tick:
                    status = M.cycle(self.base())
                tried.append([s['path'] for s in tick.call_args_list[-1].args[0]['sources']])
        return tried, status

    def test_a_drive_that_does_not_answer_goes_to_the_back_of_the_queue(self):
        tried, status = self.passes((1000, self.NOT_UP), (2800, self.NOT_UP), (4600, {'container': True, 'running': True}))
        self.assertEqual(tried, [[self.A], [self.B], ['/srv/own']])
        self.assertTrue(any('/Volumes/Alpha' in p and '/Volumes/Beta' in p for p in status['problems']), status['problems'])

    def test_it_is_tried_again_later_and_the_fault_clears_when_it_answers(self):
        later = 1000 + M.UNANSWERED_FOR_S
        tried, status = self.passes((1000, self.NOT_UP), (later, {'container': True, 'running': True}))
        self.assertEqual(tried, [[self.A], [self.A]])
        self.assertEqual(status['problems'], [])

    STUCK = '10 D 41 500 7 \n11 - 5 90 2 \n==\n10 D 41 500 7 \n11 - 6 90 2 \n'   # 11 polls the line: processor time, no reads
    MOVING = '10 D 41 500 7 \n==\n10 D 43 900 8 \n'   # a slow disk: waiting both times, and reading

    def cycle_once(self, ledger, now, ticks, readers=MOVING, vm='Stopped', base=None):
        """One cycle on a saved ledger. Returns (status, saved ledger, tick calls, host commands)."""
        import tempfile, json, copy
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'cycle.json').write_text(json.dumps(ledger))
            with patch.object(M, 'STATE', state), patch.object(M.time, 'time', return_value=now), \
                    patch.object(M, 'plan', return_value=[]), \
                    patch.object(M, 'exec_', return_value=(0 if readers else 127, readers, '')), \
                    patch.object(M, 'vm_status', return_value=(vm, [])), \
                    patch.object(M, 'run', return_value=(0, '', '')) as run, \
                    patch.object(M, 'tick', side_effect=copy.deepcopy(ticks)) as tick:
                status = M.cycle(base or self.base())
            return status, json.loads((state / 'cycle.json').read_text()), tick.call_args_list, [c.args[1] for c in run.call_args_list]

    def done(self, *names):
        paths = {'own': ['/srv/own'], 'beta': ['/Volumes/Beta']}
        return {n: {'completed_at': 1000, 'start': {'at': 900}, 'paths': paths[n]} for n in names}

    def test_with_only_stuck_drives_left_it_rests_and_says_so(self):
        ledger = {'receipts': self.done('own'), 'unanswered': {'/Volumes/Beta': 1000}, 'phase': 'own',
                  'phase_config': M.priority_config(self.base(), self.base()['priority_batches'][0])}
        status, saved, ticks, _run = self.cycle_once(ledger, 2000, [{'running': False, 'actions': [], 'problems': []}])
        self.assertEqual([t.kwargs.get('dry') for t in ticks], [True])   # looked, started nothing
        self.assertTrue(any('/Volumes/Beta' in p and 'nothing else is due' in p for p in status['problems']), status)
        self.assertEqual(saved['phase'], 'own')

    def stalled(self, since):
        return {'receipts': {}, 'phase': 'beta', 'moved': {'mark': [100, 5000], 'at': since},
                'phase_config': M.priority_config(self.base(), self.base()['priority_batches'][1])}

    RUNNING = {'running': True, 'container': True, 'last_start': {'at': 100}, 'progress': {'sent_bytes': 5000}, 'actions': [], 'problems': []}

    def test_a_run_that_sends_nothing_for_hours_is_stopped_and_the_rest_goes_on(self):
        now = 10000 + M.STALLED_FOR_S
        status, saved, ticks, ran = self.cycle_once(self.stalled(10000), now, [self.RUNNING], self.STUCK)
        # Docker must not start the same container again when the VM comes back: it would open the same file.
        self.assertEqual(ran, [['docker', 'update', '--restart=no', M.NAME], ['limactl', 'stop', '-f', 'v']])
        self.assertEqual(len(ticks), 1)   # the VM is not started in the same pass: it still holds its files
        self.assertEqual((saved['phase'], [s['path'] for s in saved['phase_config']['sources']]), ('own', ['/srv/own']))
        self.assertEqual(saved['unanswered'], {'/Volumes/Beta': now})
        _s, _saved, ticks, _r = self.cycle_once(saved, now + 1800, [{'running': False}, {'container': True, 'running': True}])
        self.assertEqual([s['path'] for s in ticks[-1].args[0]['sources']], ['/srv/own'])
        self.assertTrue(any('stopped beta' in p for p in status['problems']), status['problems'])

    def test_a_slow_scan_a_recent_byte_or_a_new_byte_keeps_the_run(self):
        late = 10000 + M.STALLED_FOR_S
        moved = {**self.RUNNING, 'progress': {'sent_bytes': 6000}}
        for now, seen, readers in ((late, self.RUNNING, self.MOVING), (late, self.RUNNING, '10 - 1 5 5 \n==\n10 - 1 5 5 \n'),
                                   (late, self.RUNNING, '10 D 1 5 5 \n==\n10 D 9 5 5 \n'),   # a walk over file names reads nothing
                                   (late, self.RUNNING, '10 D 1 5 5 \n11 - 1 5 5 \n==\n10 D 1 5 5 \n11 - 1 8 6 \n'),   # another one reads
                                   (late, self.RUNNING, '10 D 1 5 5 \n==\n12 D 1 5 5 \n'),
                                   (late, self.RUNNING, '==\n'), (late - 60, self.RUNNING, self.STUCK), (late, moved, self.STUCK)):
            _status, saved, ticks, ran = self.cycle_once(self.stalled(10000), now, [seen, {'container': True, 'running': True}], readers)
            self.assertEqual(ran, [])
            self.assertEqual([s['path'] for s in ticks[-1].args[0]['sources']], ['/Volumes/Beta'])
        self.assertEqual(saved['moved'], {'mark': [100, 6000], 'at': late})

    def test_the_stall_clock_runs_across_ticks(self):
        ledger = {k: v for k, v in self.stalled(0).items() if k != 'moved'}
        stops = []
        for minutes in range(0, 151, 30):
            _s, ledger, _t, ran = self.cycle_once(ledger, 10000 + minutes * 60, [self.RUNNING, {'container': True, 'running': True}], self.STUCK)
            if ran:
                stops.append(minutes)
                break
        self.assertEqual(stops, [120])
        self.assertNotIn('moved', ledger)

    def test_a_stop_that_fails_or_a_check_that_fails_is_reported_and_changes_nothing(self):
        now = 10000 + M.STALLED_FOR_S
        for readers, vm, said in ((self.STUCK, 'Running', 'could not be stopped'), ('', 'Stopped', 'could not be checked'),
                                  ('10 D 41 \n==\n10 D 41 \n', 'Stopped', 'could not be checked')):   # counts not readable
            status, saved, ticks, _ran = self.cycle_once(self.stalled(10000), now, [self.RUNNING, {'container': True, 'running': True}], readers, vm)
            self.assertTrue(any(said in p for p in status['problems']), status['problems'])
            self.assertEqual((saved['phase'], saved.get('unanswered'), saved['moved']['at']), ('beta', None, 10000))
            self.assertEqual([s['path'] for s in ticks[-1].args[0]['sources']], ['/Volumes/Beta'])

    def test_a_stopped_run_earns_no_receipt_from_the_run_before_it(self):
        from unittest.mock import patch
        now = 10000 + M.STALLED_FOR_S
        spec = M.spec_hash(M.priority_config(self.base(), self.base()['priority_batches'][1]), [])
        before = {'epoch': 60, 'status': 'Success', 'failed': 0, 'considered': 1, 'backed_up': 1, 'present': 0}
        seen = {**self.RUNNING, 'spec': spec, 'last_success': before, 'last': before,
                'last_start': {'at': 100, 'spec': spec, 'source_paths': {'Beta': {'path': '/Volumes/Beta'}}}}
        ledger = self.stalled(10000); ledger['moved']['mark'] = [100, 5000]
        with patch.object(M, 'count_source_files', return_value=1):
            status, saved, _t, _r = self.cycle_once(ledger, now, [seen, {'container': True, 'running': True}], self.STUCK)
        self.assertEqual((saved['receipts'], saved['attempts']), ({}, {'beta': [100]}))
        self.assertFalse(any('file-count' in p for p in status['problems']), status['problems'])

    def test_the_next_tick_does_not_find_the_stopped_run_and_the_scope_stays_due(self):
        now = 10000 + M.STALLED_FOR_S
        status, _saved, _t, _r = self.cycle_once(self.stalled(10000), now, [self.RUNNING], self.STUCK)
        self.assertEqual((status['last_start'], status['running']), ({'stopped': now}, False))
        # Due, though another scope succeeded an hour ago.
        self.assertTrue(M.due(20000, {'epoch': 16400, 'status': 'Success', 'failed': 0}, 24, 'spec', status['last_start'], False))

    def test_one_bad_file_on_a_drive_that_answers_is_set_aside_after_three_stalls(self):
        now = 10000 + M.STALLED_FOR_S
        beta = M.priority_config(self.base(), self.base()['priority_batches'][1])
        seen = {**self.RUNNING, 'last_start': {'at': 1000, 'spec': M.spec_hash(beta, [])}}
        ledger = {**self.stalled(10000), 'moved': {'mark': [1000, 5000], 'at': 10000}, 'attempts': {'beta': [1, 2]}}
        _s, saved, _t, _r = self.cycle_once(ledger, now, [seen, {'container': True, 'running': True}], self.STUCK)
        self.assertEqual((saved['gave_up'], saved['unanswered']), ({'beta': now}, {'/Volumes/Beta': now}))

    def test_a_stall_on_the_macs_own_disk_cannot_hold_the_queue_for_ever(self):
        now = 10000 + M.STALLED_FOR_S
        own = M.priority_config(self.base(), self.base()['priority_batches'][0])
        seen = {**self.RUNNING, 'last_start': {'at': 1000, 'spec': M.spec_hash(own, [])}}
        ledger = {**self.stalled(10000), 'moved': {'mark': [1000, 5000], 'at': 10000},
                  'phase': 'own', 'phase_config': own, 'attempts': {'own': [1, 2]}}
        status, saved, ticks, _r = self.cycle_once(ledger, now, [seen, {'container': True, 'running': True}], self.STUCK)
        self.assertEqual((saved['gave_up'], saved['phase']), ({'own': now}, 'beta'))
        self.assertTrue(any('own ended 3 times' in p and 'stalled' in p for p in status['problems']), status['problems'])

    def test_rest_after_a_stop_does_not_claim_a_running_machine_or_work_it_did_not_do(self):
        now = 10000 + M.STALLED_FOR_S
        ledger = {**self.stalled(10000), 'receipts': {'own': {'completed_at': now, 'start': {'at': now}, 'paths': ['/srv/own']}}}
        seen = {**self.RUNNING, 'host_vm': 'Running', 'actions': ['would start backup']}
        with mock.patch.object(M, 'wake') as woken:       # it was stopped a moment ago and holds its files still
            status, _saved, ticks, _r = self.cycle_once(ledger, now, [seen], self.STUCK)
        self.assertEqual((len(ticks), woken.call_count), (1, 0))
        self.assertEqual((status['host_vm'], status['running'], status['progress']), ('down', False, None))
        off = {**self.RUNNING, 'running': False, 'host_vm': 'down', 'problems': [], 'actions': []}
        with mock.patch.object(M, 'wake') as woken:       # one that was off before this tick is started for the question
            self.cycle_once(ledger, now, [off, {'container': True, 'running': True}], '')
        self.assertEqual(woken.call_count, 1)
        self.assertFalse(any(a.startswith('would') for a in status['actions']), status['actions'])

    HUNG = '27700 cron\n27700 idrive\n27698 df\n27698 grep\n'   # the client's first act, `df`, unanswered for hours

    def test_a_client_a_drive_never_answered_is_stopped_early_and_only_the_drive_is_blamed(self):
        now = 10000 + 1800   # long before STALLED_FOR_S, and there is no upload process to look at
        beta = M.priority_config(self.base(), self.base()['priority_batches'][1])
        seen = {**self.RUNNING, 'progress': None, 'last_start': {'at': 1000, 'spec': M.spec_hash(beta, [])}}
        ledger = {**self.stalled(10000), 'moved': {'mark': [1000, None], 'at': 10000}, 'attempts': {'beta': [1, 2]}}
        status, saved, ticks, ran = self.cycle_once(ledger, now, [seen], self.HUNG)
        self.assertEqual(ran, [['docker', 'update', '--restart=no', M.NAME], ['limactl', 'stop', '-f', 'v']])
        self.assertEqual((saved['unanswered'], saved['phase'], len(ticks)), ({'/Volumes/Beta': now}, 'own', 1))
        self.assertEqual((saved.get('gave_up'), saved['attempts']), (None, {'beta': [1, 2]}))
        self.assertTrue(any('stopped beta' in p and 'had not answered' in p for p in status['problems']), status['problems'])

    def test_a_hang_with_no_drive_to_blame_still_counts_against_the_folder(self):
        own = M.priority_config(self.base(), self.base()['priority_batches'][0])
        seen = {**self.RUNNING, 'last_start': {'at': 1000, 'spec': M.spec_hash(own, [])}}
        ledger = {**self.stalled(10000), 'phase': 'own', 'phase_config': own, 'attempts': {'own': [1, 2]}}
        _s, saved, _t, _r = self.cycle_once(ledger, 11800, [seen, {'container': True, 'running': True}], self.HUNG)
        self.assertEqual(saved['gave_up'], {'own': 11800})

    def test_a_quick_df_or_one_that_cannot_be_seen_keeps_the_run(self):
        for seen in ('30 df\n900 idrive\n', '900 dfx\n', 'garbage\n', ''):
            _s, saved, _t, ran = self.cycle_once(self.stalled(10000), 11800, [self.RUNNING, {'container': True, 'running': True}], seen)
            self.assertEqual((ran, saved['phase']), ([], 'beta'))

    def test_a_running_bulk_is_not_interrupted_to_rest(self):
        base = {**self.base(), 'preempt_bulk_for_priority': True}
        ledger = {'receipts': self.done('own', 'beta'), 'unanswered': {'/Volumes/Gone': 1500}, 'phase': 'bulk', 'phase_config': base}
        _s, saved, ticks, _r = self.cycle_once(ledger, 2000, [self.RUNNING, {'container': True, 'running': True}], base=base)
        self.assertEqual((saved['phase'], len(ticks)), ('bulk', 2))

    def test_the_reader_sample_reads_state_and_bytes(self):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for pid, stat, io in (('10', '10 (idevsutil_dedup) D 1 4 4 0 4 6 1 2 3 4 30 11 0 0', 'rchar: 500\nwchar: 3\nsyscr: 7\n'),
                                  ('11', '11 (idevsutil_dedup) S 1 4 4 0 4 6 1 2 3 4 3 2 0 0', 'rchar: 90\nwchar: 3\nsyscr: 2\n'),
                                  ('12', '12 (bash) D 1 4', 'rchar: 1\nsyscr: 1\n')):
                d = Path(tmp) / pid; d.mkdir(); (d / 'stat').write_text(stat + '\n'); (d / 'io').write_text(io)
            (Path(tmp) / '13').mkdir()   # ended between the listing and the read
            done = subprocess.run(['sh', '-c', M.READERS], env={'PROC': tmp, 'PATH': '/usr/bin:/bin'}, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, '10 D 41 500 7 \n11 - 5 90 2 \n'))

    def stop_frozen(self, before, after=None, rc=0):
        """`idrive-ingest stop-frozen` on a VM whose client processes look like this, a minute apart."""
        import io, contextlib
        ran, out = [], before + '==\n' + (before if after is None else after)
        with mock.patch.object(M, 'load_config', return_value={'vm': 'v'}), \
                mock.patch.object(M, 'exec_', side_effect=lambda _c, script, _t: (rc, out, '') if '==' in script else (0, '', '')), \
                mock.patch.object(M, 'run', side_effect=lambda _c, args, timeout=0: ran.append(args) or (0, '', '')), \
                mock.patch.object(M, 'vm_status', return_value=('Stopped', None)), contextlib.redirect_stdout(io.StringIO()):
            return M.main(['stop-frozen']), ran

    def test_a_client_frozen_on_a_file_is_stopped_when_asked(self):
        # 30 Dec 2026: the helper and `df` waited for ~/Downloads, which macOS would not open; an interrupt cannot end them.
        code, ran = self.stop_frozen('232 D 1 1343488 90 \n323 D 0 12 3 \n')
        self.assertEqual((code, ran), (0, [['docker', 'update', '--restart=no', M.NAME], ['limactl', 'stop', '-f', 'v']]))

    def test_a_client_that_moves_or_cannot_be_seen_is_never_stopped_when_asked(self):
        frozen = '232 D 1 500 9 \n'
        for name, before, after, rc in (
                ('it read something', frozen, '232 D 1 900 9 \n', 0),
                ('it used the processor', frozen, '232 D 2 500 9 \n', 0),
                ('another process works on', frozen + '40 - 5 90 2 \n', frozen + '40 - 6 90 2 \n', 0),
                ('one ended meanwhile', frozen + '40 - 5 90 2 \n', frozen, 0),
                ('nothing waits on a file', '232 - 1 500 9 \n', None, 0),
                ('no client at all', '', None, 0),
                ('its counts are hidden', '232 D 1 \n', None, 0),
                ('the VM did not answer', frozen, None, 1)):
            with self.subTest(name):
                self.assertEqual(self.stop_frozen(before, after, rc), (1, []))

    def test_the_client_sample_covers_the_helper_and_df(self):
        import subprocess, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for pid, stat in (('10', '10 (idrive) D 1 4 4 0 4 6 1 2 3 4 1 0 0 0'), ('11', '11 (df) D 1 4 4 0 4 6 1 2 3 4 0 0 0 0'),
                              ('12', '12 (idevsutil_dedup) S 1 4 4 0 4 6 1 2 3 4 3 2 0 0'), ('13', '13 (cron) D 1 4 4 0 4 6 1 2 3 4 0 0 0 0')):
                d = Path(tmp) / pid; d.mkdir(); (d / 'stat').write_text(stat + '\n'); (d / 'io').write_text('rchar: 5\nsyscr: 7\n')
            done = subprocess.run(['sh', '-c', M.CLIENT_PROCESSES], env={'PROC': tmp, 'PATH': '/usr/bin:/bin'}, capture_output=True, text=True)
        self.assertEqual(done.stdout, '10 D 1 5 7 \n11 D 0 5 7 \n12 - 5 5 7 \n')

    def test_a_fault_with_no_external_drive_in_it_blames_no_drive(self):
        c = self.base()
        ledger = {'receipts': {}}
        self.assertFalse(M.note_drives(ledger, M.priority_config(c, c['priority_batches'][0]), dict(self.NOT_UP), 1000))
        self.assertNotIn('unanswered', ledger)


class PriorityCycle(unittest.TestCase):
    def test_scoped_mount_keeps_existing_cloud_path_and_masks(self):
        base=cfg(sources=[{'name':'Archive','path':'/Volumes/Archive','mask':[{'path':'laptop/cache','why':'cache'}]}])
        scoped=M.priority_config(base,{'paths':['/Volumes/Archive/laptop']})
        source=M.plan(scoped,isdir=lambda p:True)[0]
        self.assertEqual(source['name'],'Archive/laptop')
        self.assertEqual(source['path'],'/Volumes/Archive/laptop')
        self.assertEqual(source['masks'],['cache'])
        args,_=M.container_args(scoped,[source])
        self.assertIn('type=bind,src=/Volumes/Archive/laptop,dst=/backup/Archive/laptop,readonly',args)
        self.assertNotIn('/Volumes/Archive/laptop:/backup/Archive/laptop:ro',args)

    def test_priority_never_selects_outside_or_masked_data(self):
        base=cfg(sources=[{'name':'A','path':'/data','mask':['skip']}])
        for path in ['/other','/data/skip/deep','/data/../outside']:
            with self.assertRaises(ValueError):M.priority_config(base,{'paths':[path]})

    def test_priority_then_bulk_then_next_priority_cycle(self):
        base=cfg(sources=[{'name':'A','path':'/data'}],priority_batches=[{'name':'laptop','paths':['/data/laptop'],'every_h':24}])
        self.assertEqual(M.cycle_choice(base,{},100000)[0],'laptop')
        receipts={'receipts':{'laptop':{'completed_at':100000,'paths':['/data/laptop']}}}
        self.assertEqual(M.cycle_choice(base,receipts,100001)[0],'bulk')
        self.assertEqual(M.cycle_choice(base,receipts,200000)[0],'laptop')

    def test_new_verified_offload_requeues_priority_even_after_recent_success(self):
        base=cfg(sources=[{'name':'A','path':'/data'}],priority_batches=[{'name':'laptop','paths':['/data/laptop'],'every_h':24}],
                 _priority_requests={'/data/laptop/papers':100050})
        ledger={'receipts':{'laptop':{'completed_at':100100,'paths':['/data/laptop'],'start':{'at':100000}}}}
        self.assertEqual(M.cycle_choice(base,ledger,100101)[0],'laptop')
        ledger['receipts']['laptop']['start']['at']=100051
        self.assertEqual(M.cycle_choice(base,ledger,100101)[0],'bulk')

    def test_new_folder_gets_narrow_confirmation_before_broad_archive(self):
        base=cfg(sources=[{'name':'A','path':'/data'}],
                 priority_batches=[{'name':'archive','paths':['/data/laptop']}],
                 scope_verified_requests=True,_priority_requests={'/data/laptop/new-folder':100050})
        name,scoped=M.cycle_choice(base,{},100100)
        self.assertTrue(name.startswith('verified-offload-'))
        self.assertEqual(scoped['sources'][0]['path'],'/data/laptop/new-folder')
        self.assertEqual(scoped['sources'][0]['mount_at'],'A/laptop/new-folder')
        ledger={'receipts':{name:{'completed_at':100100,'paths':['/data/laptop/new-folder'],
                                  'start':{'at':100060}}}}
        self.assertEqual(M.cycle_choice(base,ledger,100101)[0],'archive')
        base['_priority_requests']['/data/laptop/new-folder']=100102
        self.assertEqual(M.cycle_choice(base,ledger,100103)[0],name)

    def test_exact_configured_request_keeps_existing_phase(self):
        base=cfg(sources=[{'name':'A','path':'/data'}],
                 priority_batches=[{'name':'papers','paths':['/data/laptop/papers']},
                                   {'name':'archive','paths':['/data/laptop']}],
                 scope_verified_requests=True,_priority_requests={'/data/laptop/papers':100050})
        self.assertEqual(M.cycle_choice(base,{},100100)[0],'papers')

    def test_generated_request_cannot_escape_or_unmask_sources(self):
        base=cfg(sources=[{'name':'A','path':'/data','mask':['laptop/private']}],
                 priority_batches=[{'name':'archive','paths':['/data/laptop']}],scope_verified_requests=True)
        for path in ['/data/laptop/../../other','/data/laptop/private/files']:
            base['_priority_requests']={path:100050}
            with self.assertRaises(ValueError):M.cycle_choice(base,{},100100)

class VerifiedRequestsAnySource(unittest.TestCase):
    """18 Nov 2026: offloads land on whichever pool drive has room, so a verified folder on any
    configured source must get its own narrow scope, while masks and escapes stay refused."""
    def base(self):
        return cfg(sources=[{'name':'A','path':'/data'},{'name':'Pool','path':'/pool','mask':['skip']}],
                   priority_batches=[{'name':'archive','paths':['/data/laptop']}],scope_verified_requests=True)

    def test_folder_on_another_source_gets_a_narrow_scope(self):
        base=self.base();base['_priority_requests']={'/pool/laptop-archives/Pictures/old':100050}
        name,scoped=M.cycle_choice(base,{},100100)
        self.assertTrue(name.startswith('verified-offload-'))
        self.assertEqual(scoped['sources'][0]['path'],'/pool/laptop-archives/Pictures/old')
        self.assertEqual(scoped['sources'][0]['mount_at'],'Pool/laptop-archives/Pictures/old')

    def test_without_the_switch_only_batch_roots_count(self):
        base=self.base();base['scope_verified_requests']=False
        base['_priority_requests']={'/pool/laptop-archives/x':100050}
        self.assertEqual(M.cycle_choice(base,{},100100)[0],'archive')

    def test_request_command_refuses_masked_and_outside_paths(self):
        import json,os,tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            conf=Path(tmp)/'c.json';conf.write_text(json.dumps(self.base()))
            with patch.object(M,'CONFIG',conf),patch.object(M,'STATE',Path(tmp)/'state'):
                for bad in ['/pool/skip/x','/elsewhere/x','/pool/a/../../etc']:
                    with self.assertRaises(ValueError):M.main(['request',bad,'100'])
                self.assertEqual(M.main(['request','/pool/laptop-archives/ok','100']),0)
                self.assertIn('/pool/laptop-archives/ok',json.loads((Path(tmp)/'state/priority-requests.json').read_text()))


class FollowRuns(unittest.TestCase):
    """31 Dec 2026: one run per half-hourly check, so 20 runs of a minute each held up a home without a copy for hours."""
    def play(self, ages, results, statuses, **config):
        """main(['tick']) on a clock of its own. `ages`: what backup_age answers in turn (the last answer repeats);
        `results`: the newest entry of the client's list at each look; `statuses`: what each check returns. -> (checks,
        seconds)."""
        import contextlib, io, json, tempfile, time
        clock = [1000.0]
        # The tool's own clock only: with Python's `sleep` replaced, a wait inside subprocess moved this clock too, and
        # on a busy Mac the checks seemed to take seconds longer (1 Jan 2027).
        own = types.SimpleNamespace(**{**vars(time), 'time': lambda: clock[0],
                                       'sleep': lambda s: clock.__setitem__(0, clock[0] + s)})
        def turn(values):
            values = list(values)
            def answer(*_a, **_k):
                value = values.pop(0) if len(values) > 1 else values[0]
                if isinstance(value, Exception):
                    raise value
                return value
            return answer
        conf = cfg(priority_batches=[{'name': 'b', 'paths': ['/p']}], **config)
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'c.json'
            file.write_text(json.dumps(conf))
            with mock.patch.multiple(M, CONFIG=file, STATE=Path(tmp) / 'state', backup_age=turn(ages),
                                     runs=turn([[e if isinstance(e, dict) else {'epoch': e, 'status': 'Success'}] if e else None
                                                for e in results])), \
                    mock.patch.object(M, 'cycle', side_effect=list(statuses)) as checks, \
                    mock.patch.object(M, 'time', own), \
                    contextlib.redirect_stdout(io.StringIO()):
                M.main(['tick'])
        return checks.call_count, clock[0] - 1000

    @staticmethod
    def status(running=True, last=500, problems=(), phase='verified-offload-1', actions=('started backup',)):
        return {'running': running, 'actions': list(actions), 'problems': list(problems), 'last': {'epoch': last},
                'cycle': {'phase': phase}}

    def test_a_run_that_ends_early_is_followed_by_the_next(self):
        checks, _s = self.play([20, None], [600], [self.status(), self.status(running=False, last=600)], follow_runs_h=4)
        self.assertEqual(checks, 2)

    def test_an_update_of_the_program_ends_the_job(self):
        with mock.patch.object(M, 'version', side_effect=[M.STARTED_AS, OSError(), M.STARTED_AS, (1, 2)]):
            self.assertEqual(self.play([20], [500], [self.status()] * 9, follow_runs_h=4), (1, 4 * M.FOLLOW_EVERY_S))
        self.assertEqual(M.version(), M.STARTED_AS)

    def test_it_waits_until_the_client_has_written_the_result(self):
        """The process is gone some seconds before its log is there; the older run's log must not stand in for it."""
        checks, seconds = self.play([None], [500, None, 600], [self.status(), self.status(running=False)], follow_runs_h=4)
        self.assertEqual((checks, seconds), (2, 90))

    def test_the_entry_of_a_run_that_is_going_is_no_result(self):
        """The client lists a run as "Running" from its start and renames the entry at the end, some seconds after the
        process has gone. 31 Dec 2026: a check that came in the middle took it for the result before this one."""
        going, done = {'epoch': 600, 'status': 'Running'}, {'epoch': 600, 'status': 'Success'}
        found = dict(self.status(actions=()), last=going)
        self.assertEqual(self.play([20, None], [going, done], [found, self.status(running=False)], follow_runs_h=4), (2, 90))
        self.assertEqual(self.play([20, None], [going, done], [self.status(), self.status(running=False)], follow_runs_h=4), (2, 90))

    def test_a_long_run_is_looked_at_every_half_hour(self):
        """Only a check sees that a run has stalled, and gives it the speed the line can carry now."""
        checks, seconds = self.play([20], [500], [self.status()] * 20, follow_runs_h=4)
        self.assertEqual(checks, 8)
        self.assertLess(seconds, 4 * 3600)

    def test_a_client_that_went_without_a_result_does_not_hold_the_queue(self):
        checks, seconds = self.play([20, None], [500], [self.status(), self.status(running=False)], follow_runs_h=4)
        self.assertEqual((checks, seconds), (2, 1800))

    def test_the_time_counts_from_the_start_of_the_first_check(self):
        endless = (self.status(last=n) for n in range(500, 600))
        checks, seconds = self.play([None], range(501, 700), endless, follow_runs_h=1 / 12)
        self.assertLess(seconds, 300)
        self.assertEqual(checks, 10)

    def test_a_run_an_earlier_check_started_is_followed_too(self):
        """31 Dec 2026: a run of 38 minutes outlasted the check that had started it, and the next one began 18 minutes late."""
        found = self.status(actions=())
        self.assertEqual(self.play([20, None], [600], [found, self.status(running=False)], follow_runs_h=4)[0], 2)

    def test_a_check_without_a_run_or_with_a_problem_ends(self):
        """A scope without a receipt may not start again within the hour: following it would spin."""
        for status in (self.status(running=False), self.status(problems=['count failed']), self.status(phase='bulk')):
            self.assertEqual(self.play([None], [600], [status], follow_runs_h=4), (1, 0))

    def test_a_client_that_cannot_be_asked_is_left_alone(self):
        self.assertEqual(self.play([RuntimeError('no answer')], [600], [self.status()], follow_runs_h=4)[0], 1)

    def test_without_the_setting_nothing_waits(self):
        self.assertEqual(self.play([None], [600], [self.status()]), (1, 0))

    def test_a_setting_changed_meanwhile_counts(self):
        with mock.patch.object(M, 'load_config', side_effect=[
                cfg(priority_batches=[1], follow_runs_h=4), cfg(priority_batches=[2])]):
            self.assertEqual(self.play([None], [600], [self.status(), self.status(last=600)])[0], 2)


class DeadQuestion(unittest.TestCase):
    """31 Dec 2026: the client asked the server for its quota, the answer broke off, and the run waited for it without end."""
    def test_only_a_question_older_than_two_minutes_is_ended(self):
        import subprocess
        asked = []
        def execute(_cfg, script, timeout=60):
            asked.append(script)
            fake = ("pgrep() { printf '11\\n12\\n13\\n'; }; kill() { :; }; "
                    "ps() { case $4 in 11) echo '  30';; 12) echo ' 400';; esac; }; ")      # 13 has just ended
            done = subprocess.run(['sh', '-c', fake + script], capture_output=True, text=True)
            return done.returncode, done.stdout, done.stderr
        with mock.patch.object(M, 'exec_', side_effect=execute):
            self.assertEqual(M.drop_dead_question(cfg()), 1)
        # Its own shell and the client's wrapper carry the same words, but do not begin with the program's path.
        self.assertIn("pgrep -f '^/opt/IDriveForLinux/idriveIt/idevsutil", asked[0])

    def test_no_answer_from_the_container_ends_nothing(self):
        with mock.patch.object(M, 'exec_', return_value=(127, '', 'timeout')):
            self.assertEqual(M.drop_dead_question(cfg()), 0)

    def test_a_waiting_check_ends_it_and_the_room_is_asked_before_a_start(self):
        import inspect
        calls = []
        with mock.patch.multiple(M, backup_age=mock.Mock(side_effect=[20, None]), runs=lambda c: [{'epoch': 600}],
                                 drop_dead_question=calls.append), mock.patch.object(M.time, 'sleep'):
            self.assertTrue(M.follow('c', FollowRuns.status(), M.time.time() + 1500))
        self.assertEqual(calls, ['c'])
        tick = inspect.getsource(M.tick)
        self.assertLess(tick.index('storage(cfg)'), tick.index('./idrive --backup" /dev/null'))


class CycleTransitions(unittest.TestCase):
    def test_priority_success_is_not_a_full_success_when_bulk_starts(self):
        import tempfile,json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'data/laptop').mkdir(parents=True);state=root/'state';state.mkdir()
            base=cfg(sources=[{'name':'A','path':str(root/'data')}],priority_batches=[{'name':'laptop','paths':[str(root/'data/laptop')]}])
            phase=M.priority_config(base,base['priority_batches'][0]);sources=M.plan(phase);signature=M.spec_hash(phase,sources)
            start={'at':100,'spec':signature,'sources':[sources[0]['name']],
                   'source_paths':{sources[0]['name']:{'path':sources[0]['path'],'masks':[]}}}
            observed={'running':False,'last_start':start,'last_success':{'epoch':110,'status':'Success','failed':0,'considered':1,'backed_up':1,'present':0},'spec':signature}
            phase['client_excludes'] = ['.lake/']
            (state/'cycle.json').write_text(json.dumps({'phase':'laptop','phase_config':phase,'receipts':{}}))
            with patch.object(M,'STATE',state),patch.object(M.time,'time',return_value=100000),patch.object(M,'tick',side_effect=[observed,{'running':True}]) as tick,patch.object(M,'exec_',return_value=(0,'1','')) as execute:
                result=M.cycle(base)
            self.assertIn('*/.lake', execute.call_args.args[1])
            self.assertEqual(result['held'],{sources[0]['name']:110})
            self.assertFalse(tick.call_args_list[-1].kwargs['publish'])
            self.assertEqual(result['cycle']['phase'],'bulk')
            self.assertIsNone(result['last_full_success_epoch'])
            self.assertEqual(result['scope_receipts'][0]['paths'],[str(root/'data/laptop')])
            self.assertEqual(tick.call_args_list[-1].args[0]['sources'],base['sources'])

    def test_dry_completion_exposes_proof_without_starting_next_scope(self):
        import tempfile,json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'data/laptop').mkdir(parents=True);state=root/'state';state.mkdir()
            base=cfg(sources=[{'name':'A','path':str(root/'data')}],priority_batches=[{'name':'laptop','paths':[str(root/'data/laptop')]}])
            phase=M.priority_config(base,base['priority_batches'][0]);sources=M.plan(phase);signature=M.spec_hash(phase,sources)
            start={'at':100,'spec':signature,'sources':[sources[0]['name']],
                   'source_paths':{sources[0]['name']:{'path':sources[0]['path'],'masks':[]}}}
            observed={'running':False,'last_start':start,'last_success':{'epoch':110,'status':'Success','failed':0,'considered':1,'backed_up':1,'present':0},'spec':signature}
            (state/'cycle.json').write_text(json.dumps({'phase':'laptop','phase_config':phase,'receipts':{}}))
            with patch.object(M,'STATE',state),patch.object(M.time,'time',return_value=100000),patch.object(M,'tick',side_effect=[observed,{'running':True}]) as tick,patch.object(M,'exec_',return_value=(0,'1','')):
                result=M.cycle(base,dry=True)
            self.assertEqual(result['cycle']['next'],'bulk')
            self.assertEqual(result['scope_receipts'][0]['paths'],[str(root/'data/laptop')])
            self.assertEqual(tick.call_count,1)
            self.assertEqual(json.loads((state/'cycle.json').read_text())['receipts'],{})

    def test_skipped_file_prevents_priority_completion(self):
        import tempfile,json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'data/laptop').mkdir(parents=True);state=root/'state';state.mkdir()
            base=cfg(sources=[{'name':'A','path':str(root/'data')}],priority_batches=[{'name':'laptop','paths':[str(root/'data/laptop')]}])
            phase=M.priority_config(base,base['priority_batches'][0]);sources=M.plan(phase);signature=M.spec_hash(phase,sources)
            start={'at':100,'spec':signature,'sources':[sources[0]['name']],
                   'source_paths':{sources[0]['name']:{'path':sources[0]['path'],'masks':[]}}}
            observed={'running':False,'last_start':start,'last_success':{'epoch':110,'status':'Success','failed':0,'considered':1,'backed_up':1,'present':0},'spec':signature}
            (state/'cycle.json').write_text(json.dumps({'phase':'laptop','phase_config':phase,'receipts':{}}))
            with patch.object(M,'STATE',state),patch.object(M.time,'time',return_value=100000),patch.object(M,'tick',side_effect=[observed,{'running':True,'held':{'unverified':110}}]) as tick,patch.object(M,'exec_',return_value=(0,'2','')):
                result=M.cycle(base)
            self.assertEqual(result['cycle']['phase'],'laptop')
            self.assertIsNone(result['last_full_success_epoch'])
            self.assertEqual(result['scope_receipts'],[])
            self.assertEqual(result['held'],{})
            self.assertEqual(json.loads((state/'status.json').read_text())['held'],{})
            self.assertIn('file-count verification failed', result['problems'][0])

    def test_old_narrow_success_is_not_recorded_as_bulk(self):
        import tempfile,json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'data/laptop').mkdir(parents=True);state=root/'state';state.mkdir()
            base=cfg(sources=[{'name':'A','path':str(root/'data')}],priority_batches=[{'name':'laptop','paths':[str(root/'data/laptop')]}])
            phase=M.priority_config(base,base['priority_batches'][0]);signature=M.spec_hash(phase,M.plan(phase))
            observed={'running':False,'last_start':{'at':100,'spec':signature,'source_paths':{'A/laptop':{'path':str(root/'data/laptop')}}},'last_success':{'epoch':110,'status':'Success','failed':0},'spec':M.spec_hash(base,M.plan(base))}
            (state/'cycle.json').write_text(json.dumps({'phase':'bulk','phase_config':base,'receipts':{}}))
            with patch.object(M,'STATE',state),patch.object(M.time,'time',return_value=100000),patch.object(M,'tick',side_effect=[observed,{'running':True}]):
                result=M.cycle(base)
            self.assertNotIn('bulk',result['cycle']['receipts'])
            self.assertIsNone(result['last_full_success_epoch'])


class CompareIndex(unittest.TestCase):
    """compare-index.py against a real index and a real folder: what is missing must be newer than the run, or it is named."""

    def setUp(self):
        import tempfile
        loader = importlib.machinery.SourceFileLoader('compare_index', str(ROOT / 'idrive-ingest/compare-index.py'))
        spec = importlib.util.spec_from_loader('compare_index', loader)
        self.C = importlib.util.module_from_spec(spec); loader.exec_module(self.C)
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.tmp = Path(tmp.name)

    def index(self, held, waiting=()):
        import sqlite3
        db = sqlite3.connect(self.tmp / 'index')
        db.execute('create table ibfolder (DIRID integer primary key autoincrement, NAME char(1024) not null, UNIQUE(NAME))')
        db.execute('create table ibfile (FILEID integer primary key autoincrement, DIRID integer not null, NAME char(1024) not null, '
                   'BACKUP_STATUS integer DEFAULT 0, UNIQUE(DIRID, NAME))')
        for status, group in ((1, held), (0, waiting)):
            for path in group:
                folder, name = path.rsplit('/', 1)
                db.execute('insert or ignore into ibfolder (NAME) values (?)', (f"'{folder}/'",))
                db.execute('insert into ibfile (DIRID, NAME, BACKUP_STATUS) select DIRID, ?, ? from ibfolder where NAME = ?',
                           (f"'{name}'", status, f"'{folder}/'"))
        db.commit(); db.close()
        return self.C.index(str(self.tmp / 'index'))

    def compare(self, listed, held, dates, waiting=(), since=100):
        return self.C.compare([p.encode() for p in listed], self.index(held, waiting),
                              lambda missing: ({p: dates[p.decode()] for p in missing if dates.get(p.decode())},
                                               {p for p in missing if dates.get(p.decode()) == 0}), since)

    def test_a_missing_file_is_newer_gone_or_older(self):
        out = self.compare(['/backup/H/a', '/backup/H/new', '/backup/H/gone', '/backup/H/d/missed'], ['/backup/H/a'],
                           {'/backup/H/new': 100, '/backup/H/d/missed': 99, '/backup/H/gone': 0})
        self.assertEqual(out, {'files': 4, 'held': 1, 'newer': 1, 'gone': 1, 'sent': 0, 'older': 1, 'older_files': ['/backup/H/d/missed'],
                               'older_folders': [['/backup/H/d', 1]], 'newer_places': [['/backup/H', 1]], 'older_places': [['/backup/H/d', 1]]})

    def test_a_changed_file_that_the_log_says_was_sent_is_not_missed(self):
        """31 Dec 2026: the index kept 0 for 1,381 of the 1,392 changed files that a run had sent."""
        logs = self.tmp / 'LOGS'; logs.mkdir(); row = '[Wed Dec 30 11:50:50 2026] [{}] [{}] [{}] [2.71 KB]\n'.format
        (logs / '103_Success*_Manual').write_text(
            row('SUCCESS', 'INCREMENTAL', '/backup/H/a [1].txt') + '[Wed Dec 30 11:50:51 2026] [FAILED] [/backup/H/b] Reason : no.\n'
            + row('SUCCESS', '    FULL   ', '/backup/H/not asked about'))
        (logs / '-20_Success_Manual').write_text(row('SUCCESS', 'FULL', '/backup/H/c'))       # an odd name is no log
        (logs / '50_Success_Manual').write_text(row('SUCCESS', 'FULL', '/backup/H/c'))
        listed = [b'/backup/H/a [1].txt', b'/backup/H/b', b'/backup/H/c', b'/backup/H/new']
        dates = lambda missing: ({p: 300 if p.endswith(b'new') else 5 for p in missing}, set())
        out = self.C.compare(listed, self.index([]), dates, 200, *self.C.logged(str(self.tmp), 200))
        self.assertEqual((out['held'], out['sent'], out['newer'], out['older_files']), (0, 1, 1, ['/backup/H/b', '/backup/H/c']))

    def test_a_file_an_earlier_run_sent_and_nobody_changed_is_not_missed(self):
        """1 Jan 2027: a run over a home had sent 1,209 files that the index had 0 for. The next run finds them there, sends
        nothing and names none of them."""
        logs = self.tmp / 'LOGS'; logs.mkdir()
        sent, failed = '[x] [SUCCESS] [FULL] [/backup/H/{}] [1 KB]\n'.format, '[x] [FAILED] [/backup/H/{}] Reason : no.\n'.format
        (logs / '1000_Failure_Manual').write_text(sent('a') + sent('later') + sent('lost') + failed('retried') + sent('retried')
                                                  + sent('now') + sent('undated') + failed('mended'))
        (logs / '1500_Success*_Manual').write_text(failed('lost') + sent('mended'))
        (logs / '2010_Success*_Manual').write_text(failed('now'))                               # the run in question
        dates = {'a': 800, 'later': 900, 'lost': 800, 'retried': 800, 'now': 800, 'mended': 1100, 'silent': 800}
        listed = [f'/backup/H/{name}'.encode() for name in [*dates, 'undated']]
        out = self.C.compare(listed, self.index([]), lambda missing: ({f'/backup/H/{n}'.encode(): at for n, at in dates.items()}, set()), 2000,
                             *self.C.logged(str(self.tmp), 2000), lambda dated: self.C.sent_before(str(self.tmp), 2000, dated))
        # `later` changed within the two minutes before the log's name, which can be after that run began: it is not vouched for.
        self.assertEqual((out['sent'], out['older_files']), (3, [f'/backup/H/{n}' for n in ('later', 'lost', 'now', 'silent', 'undated')]))
        self.assertEqual((out['held'], out['older'], out['older_folders'], out['older_places']), (0, 5, [['/backup/H', 5]], [['/backup/H', 5]]))

    def test_a_file_the_log_only_names_as_failed_is_not_held_whatever_the_index_says(self):
        """31 Dec 2026: the index had 1 for 4,000 files that the run's log names as failed and never as sent."""
        logs = self.tmp / 'LOGS'; logs.mkdir()
        (logs / '103_Success*_Manual').write_text(
            '[x] [FAILED] [/backup/H/a] Reason : no.\n[x] [FAILED] [/backup/H/Icon\r]\n[x] [FAILED] [/backup/H/b] Reason : no.\n'
            '[x] [SUCCESS] [FULL] [/backup/H/b] [1 KB]\n')
        listed = ['/backup/H/a', '/backup/H/b', '/backup/H/c', '/backup/H/Icon\r']
        out = self.C.compare([p.encode() for p in listed], self.index(listed), lambda missing: ({p: 5 for p in missing}, set()), 200,
                             *self.C.logged(str(self.tmp), 200))
        self.assertEqual((out['held'], out['sent'], out['older_files']), (2, 0, ['/backup/H/Icon\r', '/backup/H/a']))

    def test_a_file_nobody_could_date_is_not_taken_for_gone(self):
        self.assertEqual(self.compare(['/backup/H/x'], [], {})['older'], 1)

    def test_far_too_many_missing_files_are_an_answer_of_their_own(self):
        with mock.patch.object(self.C, 'TOO_MANY', 2), self.assertRaises(self.C.TooMany) as raised:
            self.compare([f'/backup/H/{i}' for i in range(5)] + ['/backup/H/a/b/c/d/e/f/g'], [], {})
        found = raised.exception.args[0]
        self.assertEqual((found['older'], found['older_places']), (6, [['/backup/H', 5], ['/backup/H/a/b/c/d', 1]]))

    def test_new_files_are_no_fault_of_the_run_however_many(self):
        """31 Dec 2026: the check gave up at 200,000 files not held, before it had asked for one date."""
        listed = [f'/backup/H/{i}' for i in range(11)]
        with mock.patch.object(self.C, 'TOO_MANY', 2), mock.patch.object(self.C, 'AT_ONCE', 3):
            out = self.compare(listed, ['/backup/H/0'], {p: 5 if p == '/backup/H/7' else 100 for p in listed})
            self.assertEqual([out[k] for k in ('files', 'held', 'newer', 'older')], [11, 1, 9, 1])
            with self.assertRaises(self.C.TooMany):          # it stops as soon as it knows, not at the end of the drive
                self.C.compare((p.encode() if i < 9 else 1 / 0 for i, p in enumerate(listed)), lambda folder: set(),
                               lambda missing: ({p: 5 for p in missing}, set()), 100)

    def test_the_commands_that_ask_the_container(self):
        """main() against stand-ins for docker: what each exit status means."""
        import contextlib, io, json, os, stat as st
        self.index(['/backup/H/a']); base = self.tmp / 'vol'; place = base / 'user_profile/root/me@x/Backup/DefaultBackupSet'
        place.mkdir(parents=True); (self.tmp / 'index').rename(place / 'cdp.ibenc_2.0')
        docker = self.tmp / 'docker'
        def run(listing, dates, gone):
            docker.write_text(f"""#!/bin/bash
case "$*" in
  "volume inspect"*) echo {base};;
  *pkill*) echo stopped >> {self.tmp}/stopped;;
  *"sh -c LIST"*) {listing};;
  *"xargs -0 stat"*) cat >/dev/null; {dates};;
  *"xargs -0 sh -c"*) cat >/dev/null; {gone};;
esac
""")
            docker.chmod(0o755); out = io.StringIO()
            with mock.patch.dict(os.environ, {'PATH': f"{self.tmp}:{os.environ['PATH']}"}), contextlib.redirect_stdout(out):
                self.C.main('box', '100', 'LIST')
            return json.loads(out.getvalue())
        both = r"printf '/backup/H/a\0/backup/H/b\0'"
        self.assertEqual(run(both, r"printf '150 /backup/H/b\0'", 'exit 9')['newer'], 1)
        self.assertEqual(run(both, 'exit 123', r"printf '/backup/H/b\0'")['gone'], 1)
        self.assertEqual(run(both, 'exit 123', 'true')['older'], 1)              # not dated and not seen to be gone
        self.assertEqual(run(both + '; exit 124', r"printf '150 /backup/H/b\0'", 'true'), {'slow': True})
        self.assertEqual(run("printf '/backup/H/a'; exit 124", 'true', 'true'), {'slow': True})
        for listing, dates in ((both + '; exit 1', r"printf '150 /backup/H/b\0'"), (both, 'exit 125'), (both, 'exit 124')):
            with self.assertRaises(ValueError):
                run(listing, dates, 'true')
        with self.assertRaisesRegex(ValueError, 'index changed'):
            run(both, r"printf '150 /backup/H/b\0'; touch -t 203001010000 " + f"'{place}/cdp.ibenc_2.0'", 'true')
        shut = run(both + "; printf '2\nfind: one\nfind: two\n' >&2; exit 1", r"printf '150 /backup/H/b\0'", 'true')
        self.assertEqual((shut['unlisted'], shut['unlisted_folders'], shut['older']), (2, ['find: one', 'find: two'], 0))
        (self.tmp / 'stopped').unlink()                          # the faults above ended their listing as well
        with mock.patch.object(self.C, 'TOO_MANY', 0):
            out = run(both, 'true', 'true')
            self.assertEqual((out['many'], out['older_places']), (True, [['/backup/H', 1]]))
        self.assertTrue((self.tmp / 'stopped').exists())          # the listing inside the container ends too

    def test_a_file_only_looked_at_is_not_held(self):
        out = self.compare(['/backup/H/a'], [], {'/backup/H/a': 5}, waiting=['/backup/H/a'])
        self.assertEqual((out['held'], out['older']), (0, 1))

    def test_names_with_quotes_accents_and_line_breaks(self):
        names = ["/backup/H/it's/o'clock.txt", '/backup/H/caf\u00e9/e\u0301.txt', '/backup/H/Icon\r', '/backup/H/two\nlines']
        held = self.index(names)
        self.assertEqual(self.C.compare([n.encode() for n in names], held, None, 1)['held'], 4)
        self.assertEqual(self.C.compare([b'/backup/H/caf\xc3\xa9/\xc3\xa9.txt'], held, lambda m: ({}, set()), 1)['held'], 0)   # another spelling is another file

    def test_a_listing_that_was_cut_off_is_refused(self):
        import io
        self.assertEqual(list(self.C.paths(io.BytesIO(b'/a\0/b\0'))), [b'/a', b'/b'])
        with self.assertRaises(ValueError):
            list(self.C.paths(io.BytesIO(b'/a\0/b')))

    def test_the_index_is_never_written_to(self):
        import sqlite3
        self.index(['/backup/H/a'])
        before = (self.tmp / 'index').read_bytes()
        self.C.index(str(self.tmp / 'index'))(b'/backup/H/')
        self.assertEqual(((self.tmp / 'index').read_bytes(), sorted(p.name for p in self.tmp.iterdir())), (before, ['index']))

    def test_the_answer_from_the_vm_is_used_only_when_it_is_whole(self):
        good = '{"files": 3, "held": 2, "newer": 1, "gone": 0, "older": 0, "older_files": [], "unlisted": 0}'
        for answer in ('{"slow": true}', '{"many": true, "older": 9}'):
            with mock.patch.object(M, 'run', return_value=(0, answer, '')):
                self.assertNotIn('fault', M.compare_with_index(cfg(), 100))
        for rc, out, want in ((0, good, 3), (1, good, None), (0, '', None), (0, '{"files": 3}', None)):
            with mock.patch.object(M, 'run', return_value=(rc, out, 'Traceback\nValueError: why')) as ran:
                found = M.compare_with_index(cfg(client_excludes=['.lake/']), 100)
            self.assertEqual((found.get('files'), found.get('fault')), (want, None if want else 'ValueError: why'))
        self.assertIn('*/.lake', ran.call_args.args[1][-1])
        self.assertIsNone(M.compare_with_index(cfg(client_excludes=['bad;']), 100))


class TrimLog(unittest.TestCase):
    def test_the_end_is_kept_in_the_file_that_is_still_being_written(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tick.log'
            with open(path, 'ab', buffering=0) as held:              # as launchd holds it
                held.write(b''.join(b'line %d\n' % i for i in range(1000)))
                self.assertFalse(M.trim_log(path, most=10_000, keep=100))
                self.assertTrue(M.trim_log(path, most=5_000, keep=100))
                held.write(b'next\n')
            lines = path.read_bytes().splitlines()
            self.assertEqual((lines[-2:], lines[0][:5], path.stat().st_size < 110), ([b'line 999', b'next'], b'line ', True))
            self.assertFalse(M.trim_log(Path(tmp) / 'none'))
class ServerShows(unittest.TestCase):
    """server-shows.py and what the queue does with its answer: a finished run counts when IDrive's own server has its files."""
    FILE = '<item create_time="{}"/>\n<item mod_time="2026/11/29 07:13:41"/>\n<item size="{} bytes"/>\n'
    NONE = 'ERROR /D01/backup/H/f, Reason: No such file or directory\n'

    def setUp(self):
        real = mock.patch.object(M, 'shown_by_server', SHOWN_BY_SERVER); real.start(); self.addCleanup(real.stop)
        loader = importlib.machinery.SourceFileLoader('server_shows', str(ROOT / 'idrive-ingest/server-shows.py'))
        spec = importlib.util.spec_from_loader('server_shows', loader)
        self.S = importlib.util.module_from_spec(spec); loader.exec_module(self.S)

    def test_the_sample_is_spread_over_what_was_sent_and_holds_the_last(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / 'LOGS'; logs.mkdir()
            row = '[Thu Dec 31 17:{:02d}:{:02d} 2026] [SUCCESS] [{}] [/backup/H/{}] [{}]\n'.format
            (logs / '1798736395_Success_Manual').write_text(
                ''.join(row(i // 60, i % 60, '    FULL   ', f'd/{i}', '1.50 KB') for i in range(100)) + row(1, 42, 'INCREMENTAL', "é's [1].txt", '9 bytes')
                + '[Thu Dec 31 17:01:43 2026] [FAILED] [/backup/H/no] Reason : no.\n')
            (logs / '1798740000_Success_Manual').write_text(row(59, 0, 'INCREMENTAL', 'd/0', '2 KB'))
            pick = lambda since, *untils: self.S.pick(lambda: self.S.sent_files(self.S.logs_since(tmp, 0), since), untils, 12)
            (count,), (names,), chosen = pick(0, 1798736600)
            large = [n for n in names if n in {b'/backup/H/d/%d' % i for i in range(88, 100)}]                 # the largest: of equals the last by name
            self.assertGreaterEqual(len(large), 9)
            names = [n for i, n in enumerate(names) if n == names[-1] or int(n.rsplit(b'/', 1)[1]) in {round(k * 100 / 11) for k in range(12)}]
            self.assertEqual((count, len(names), names[0], names[-1]), (101, 12, b'/backup/H/d/0', "/backup/H/é's [1].txt".encode()))
            self.assertEqual((chosen[names[-1]], chosen[names[1]][1:]), ((1798736502, None, '9 bytes'), (1798736395, '1.50 KB')))
            self.assertEqual(chosen[names[0]], (1798739940, None, '2 KB'))                        # sent again later: that is what the server has
            self.assertEqual((pick(1798736409, 1798736419)[0], pick(1798736501, 1798736600)[0]), ([10], [1]))    # after SINCE, up to UNTIL
            self.assertEqual(pick(1798739950, 1798739960), ([0], [[]], {}))
            counts, samples, _chosen = pick(0, 1798736499, 1798736600, 1798736700, 1798739940)              # each run has its own, also a small one
            self.assertEqual((counts, [len(s) > 11 for s in samples], samples[1:]), ([100, 1, 0, 1], [True, False, False, False], [[names[-1]], [], [names[0]]]))
            with open(logs / '1798736395_Success_Manual', 'a') as log:
                log.write(row(0, 37, '    FULL   ', 'video.mp4', '427.26 MB'))
            self.assertIn(b'/backup/H/video.mp4', pick(0, 1798736600)[1][0])

    def test_a_file_must_be_there_as_it_was_sent(self):
        new, changed = (1798736635, 1798734563, '26.78 KB'), (1798736635, None, '26.78 KB')      # the run began 31 Dec 16:29:23Z
        says = lambda how, came, size: self.S.stored('connection established\n' + self.FILE.format(came, size), how)
        self.assertIs(says(new, '2026/12/31 17:03:55', 27426), True)
        self.assertIs(says(new, '2026/12/31 16:30:00', 27426), True)                             # the log can write minutes late
        self.assertIs(says(new, '2026/11/21 07:19:41', 27426), False)                            # what an earlier run brought
        self.assertIs(says(changed, '2026/11/21 07:19:41', 27426), True)
        self.assertIs(says(changed, '2026/11/21 07:19:41', 27400), False)                        # still the version before
        self.assertIs(self.S.stored(self.NONE, new), False)
        self.assertIs(says((1796231008, 1796189066, '427.26 MB'), '2026/12/02 17:04:24', 0), False)      # the name without the file, 2 Dec 2026
        for no_answer in ('', 'connection established\n', 'Invalid device id.', '<item size="27426 bytes"/>'):
            self.assertIsNone(self.S.stored(no_answer, new))
        self.assertEqual([self.S.listed(t) for t in ('<item files_count="25837"/>\n<item size="86862383390 bytes"/>', self.NONE, '', 'timeout')],
                         [[25837, 86862383390], [0, 0], None, None])

    def test_a_name_that_was_there_before_counts_when_it_is_the_file_on_the_drive(self):
        """1 Jan 2027: the server had a video's name and 0 bytes. Sent again it was whole, with the date of the first try, and
        everything sent after it waited for an answer that could not come."""
        import os, tempfile
        sent = (1798796612, 1798796273, '26.78 KB')
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "a b/é.mp4"; video.parent.mkdir(); video.write_bytes(b'x' * 27426)
            when = 1795936421.7                                                                   # 29 Nov 2026 07:13:41Z, as FILE says
            places = {'/backup/H': '/nowhere', '/backup/Hx': tmp}
            says = lambda size, path='/backup/Hx/a b/é.mp4': self.S.stored(self.FILE.format('2026/12/02 17:04:24', size), sent, path.encode(), places)
            os.utime(video, (when, when))
            self.assertIs(says(27426), True)
            self.assertEqual([says(0), says(27427), says(27426, '/backup/Hx/gone'), says(27426, '/backup/H/a b/é.mp4'), says(27426, '/backup/other')], [False] * 5)
            os.utime(video, (when + 5, when + 5))                                                 # changed since: the server may have the one before
            self.assertIs(says(27426), False)
            ask = lambda _path: self.FILE.format('2026/12/02 17:04:24', 27426)
            os.utime(video, (when, when)); path = '/backup/Hx/a b/é.mp4'.encode()
            self.assertEqual([self.S.questions([1], [[path]], {path: sent}, [], ask, p)['windows'][0]['shown'] for p in (places, {})], [1, 0])

    def test_the_server_is_told_where_the_folders_of_the_late_scopes_are(self):
        ledger = {'receipts': {'a': self.scope(2000), 'b': self.scope(900)}, 'server': {'seen': 1000}}
        for r, path in zip(ledger['receipts'].values(), ('/srv/a', '/srv/b')):
            r['start'] = {'source_paths': {'D' + path: {'path': path, 'masks': []}}}
        with mock.patch.object(M, 'ask_server', return_value=self.said(9)) as asked:
            M.shown_by_server(cfg(), ledger, 5000, [], [])
        self.assertEqual(asked.call_args[0][5], {'/backup/D/srv/a': '/srv/a'})

    LISTED = '<item restype="F" size="{}" file_ver="1" mod_time="{}" thumb="0" in_trash="{}" save_time="2027/01/01 10:00:00" fname="{}" split_backup="0"/>\n'

    def test_what_a_folder_list_shows(self):
        rows = (self.LISTED.format(7, '2026/12/31 17:03:55', 0, 'b &amp; é.txt') + self.LISTED.format(9, '2026/12/31 17:03:55', 1, 'old')
                + '<item restype="D" size="0" mod_time="2026/11/20 10:01:37" save_time="2026/11/20 10:01:37" fname="sub" split_backup="0"/>\n')
        whole = 'connection established\nreceiving file list ... \n' + rows + '\nsent 4 bytes  received 129 bytes  53.20 bytes/sec\n'
        self.assertEqual(self.S.names_in(whole), {'b & é.txt'.encode(): (7, 1798736635, False), b'old': (9, 1798736635, True)})
        for part in ('', self.NONE, whole.split('\nsent ')[0], rows):                      # cut off, or no list at all
            self.assertIsNone(self.S.names_in(part))
        self.assertIn(b'a > b', self.S.names_in(whole.replace('"old"', '"a > b"')))
        self.assertIn(b'\xff', self.S.names_in(whole.replace('"old"', '"\udcff"')))
        for odd in ('fname="a" b"', 'name="old"'):                                         # a row that is not understood could be the one that says "in the bin"
            self.assertIsNone(self.S.names_in(whole.replace('fname="old"', odd)), odd)
        for a, b in (('size="9"', 'size="-"'), ('in_trash="1" ', ''), ('mod_time="2026/12/31 17:03:55"', 'mod_time="-"')):
            self.assertIsNone(self.S.names_in(whole.replace(a, b)), a)

    def test_files_that_were_sent_more_than_once(self):
        import tempfile
        row = '[Thu Dec 31 17:00:00 2026] [SUCCESS] [{}] [/backup/{}] [1 KB]\n'.format
        with tempfile.TemporaryDirectory() as tmp:
            one, two = Path(tmp) / '1', Path(tmp) / '2'
            one.write_text(row('FULL', 'D/a/once') + row('FULL', 'D/a/twice') + row('INCREMENTAL', 'D/b/changed') + row('FULL', 'D b/x') + row('FULL', 'E/x') + 'other\n')
            two.write_text(row('FULL', 'D/a/twice') + row('INCREMENTAL', 'D/b/changed') + row('FULL', 'D b/x') + row('FULL', 'E/x'))
            again = self.S.sent_again([(1, str(one)), (2, str(two))], ['/backup/D/', '/backup/F'])
            self.assertEqual(again, [b'/backup/D/a/twice', b'/backup/D/b/changed'])
            self.assertEqual([self.S.among(again, f) for f in (b'/backup/D', b'/backup/D/a', b'/backup/D/c', b'/backup/D b', b'/backup/D/a/twic')], [2, 1, 0, 0, 0])
            self.assertEqual(self.S.sent_again([(1, '/not/there')], []), [])

    def turn(self, root, *, count=65, mark=0, done=0, until=600, sources=None, refused=(), clock=lambda: 0, again=()):
        """One question about what is below `root`. The server has every file as it is there, but for self.said (the answer to a
        question by path) and self.lists (what its list of a folder shows). self.asked: the folders and files asked about."""
        import os
        self.asked = []
        def ask(path):
            name = path.decode()[len('/backup/D'):].lstrip('/'); here = os.path.join(root, name); self.asked.append(name + ('/' if os.path.isdir(here) else ''))
            if name in self.said:
                return self.said[name]
            if os.path.isdir(here):
                below = [p for d, _s, fs in os.walk(here) for f in fs if not os.path.islink(p := os.path.join(d, f))]
                return f'<item files_count="{len(below)}"/>\n<item size="{sum(map(os.path.getsize, below))} bytes"/>\n'
            return self.FILE.format('2026/12/31 17:03:55', 3).replace('2026/11/29 07:13:41', '2026/12/31 17:03:55')
        return self.S.in_turns(sources or [['/backup/D', root + '/']], count, mark, done, ask, lambda path: self.lists.get(path.decode()[len('/backup/D'):].lstrip('/'), {}),
                               until, refused, clock, again)

    WHEN = 1798736635

    def drive(self, root):
        import os
        self.names = [f'a/{i:02}' for i in range(30)] + [f'b/sub/{i:02}' for i in range(30)] + ['b/é [1].mp4', 'c/x', 'd', 'e/f/g/x', 'e/f/g/y']
        for name in self.names:
            path = Path(root) / name; path.parent.mkdir(exist_ok=True, parents=True); path.write_bytes(b'x' * 3); os.utime(path, (self.WHEN + .9, self.WHEN + .9))
        (Path(root) / 'link').symlink_to('d'); (Path(root) / 'empty').mkdir()
        self.said, self.lists = {}, {}

    def test_a_scope_is_compared_folder_by_folder(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.drive(tmp)
            whole = self.turn(tmp); self.assertEqual((whole['done'], whole['of'], whole['lacks'], self.asked), (65, [65, 195], None, ['/']))
            # Files of an earlier run: the count of the whole says more, one of its folders as well; the rest is there.
            more = '<item files_count="70"/>\n<item size="900 bytes"/>\n'
            self.said.update({'': more, 'b': more}); got = self.turn(tmp)
            self.assertEqual((got['done'], got['lacks'], got['mark']), (65, None, whole['mark']))
            self.assertEqual(sorted(self.asked), ['/', 'a/', 'b/', 'b/sub/', 'b/é [1].mp4', 'c/x', 'd', 'e/f/g/x', 'e/f/g/y'])      # few files: no look at the folder
            # The list is behind: what a folder's own list shows is not asked for by path.
            self.said['a'] = '<item files_count="28"/>\n<item size="84 bytes"/>\n'; self.lists['a'] = {b'%02d' % i: (3, self.WHEN, False) for i in range(28)}
            self.assertEqual(self.turn(tmp)['done'], 65); self.assertEqual(sorted(n for n in self.asked if n.startswith('a/')), ['a/', 'a/28', 'a/29'])
            self.lists['a'][b'03'] = (3, 5, False); self.assertEqual(self.turn(tmp)['done'], 65); self.assertIn('a/03', self.asked)       # a stale row
            self.lists['a'][b'03'] = (3, self.WHEN, True); got = self.turn(tmp); self.assertEqual((got['done'], got['lacks']), (4, '/backup/D/a/03'))      # in the bin there
            self.lists = {'c': {b'x': (3, self.WHEN, True)}}; self.assertEqual(self.turn(tmp)['lacks'], '/backup/D/c/x')             # also in a folder of one file
            self.lists = {'c': None}; got = self.turn(tmp); self.assertEqual((got['done'], got['lacks']), (62, None))                   # no answer is not "nothing in the bin"
            # A file that was sent twice: the totals are right, and the server has the older one of the same size.
            self.lists.clear(); self.assertEqual(self.turn(tmp)['done'], 65); self.assertNotIn('b/sub/07', self.asked)
            self.said['b/sub/07'] = self.FILE.format('2026/12/31 17:03:55', 3); self.assertEqual(self.turn(tmp)['done'], 65)
            got = self.turn(tmp, again=[b'/backup/D/b/sub/07']); self.assertEqual(got['lacks'], '/backup/D/b/sub/07'); self.assertNotIn('e/f/', self.asked)
            del self.said['b/sub/07']; self.assertEqual(self.turn(tmp, again=[b'/backup/D/b/sub/07'])['done'], 65)
            good = self.FILE.format('2026/12/31 17:03:55', 3).replace('2026/11/29 07:13:41', '2026/12/31 17:03:55')
            for wrong in (self.NONE, good.replace('mod_time="2026/12/31 17:03:55', 'mod_time="2026/12/31 17:03:56'), good.replace('"3 bytes"', '"0 bytes"')):
                self.said['a/05'] = wrong; got = self.turn(tmp); self.assertEqual((got['done'], got['lacks']), (6, '/backup/D/a/05'))
            self.said['a/05'] = ''; got = self.turn(tmp); self.assertEqual((got['done'], got['lacks']), (6, None))                     # no answer is not "lacks"

    def test_a_comparison_goes_on_where_it_stopped_as_long_as_nothing_changed(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.drive(tmp); self.said.update({name: '' for name in ('', 'a', 'b', 'b/sub')}); whole = self.turn(tmp); files = [n for n in self.asked if not n.endswith('/')]
            self.assertEqual((whole['done'], sorted(files)), (65, sorted(self.names)))                # nothing listed at all: each by its path
            part = self.turn(tmp, clock=lambda: 999 if len(self.asked) > 20 else 0); first = [n for n in self.asked if not n.endswith('/')]
            self.assertTrue(0 < part['done'] == len(first) < 65, part); self.assertIsNone(part['lacks'])
            self.assertEqual(self.turn(tmp, mark=part['mark'], done=part['done'])['done'], 65)
            self.assertEqual(sorted(first + [n for n in self.asked if not n.endswith('/')]), sorted(self.names))                       # nothing twice, nothing left out
            self.assertEqual(self.turn(tmp, mark=whole['mark'], done=65)['done'], 65); self.assertEqual(self.asked, [])
            self.turn(tmp, mark='another', done=64); self.assertEqual(len([n for n in self.asked if not n.endswith('/')]), 65)         # other files: from the start
            for changed in ({'count': 64}, {'sources': [['/backup/D', tmp + '/gone']]}):                             # not what the run had: no question
                self.assertIsNone(self.turn(tmp, **changed)); self.assertEqual(self.asked, [])
            self.assertEqual(self.turn(tmp, count=64, refused=['/backup/D/c/x'])['done'], 64); self.assertNotIn('c/x', self.asked)
            two = [['/backup/D/a', tmp + '/a'], ['/backup/D/b', tmp + '/b/']]
            self.assertEqual(self.turn(tmp, sources=[['/backup/D/', tmp]])['done'], 65)
            self.assertEqual(self.turn(tmp, count=61, sources=two)['done'], 61); self.assertNotIn('/', self.asked)
            os.utime(Path(tmp) / 'd', (5, 5)); self.assertNotEqual(self.turn(tmp, mark=whole['mark'], done=65)['mark'], whole['mark'])
            self.said.clear(); time = [0]
            def clock(step):
                time[0] += step; return time[0]
            self.assertEqual(self.turn(tmp, clock=lambda: clock(5), until=10)['done'], 65)           # the time was over when its drive was read: it has some minutes of its own
            self.said.update({name: '' for name in ('', 'a', 'b')}); os.utime(Path(tmp) / 'd', (self.WHEN, self.WHEN))
            self.assertEqual(self.turn(tmp, clock=lambda: 9999 if self.asked else 0)['done'], 1)     # a slow server: at least one step
            self.assertEqual(self.turn(tmp, clock=lambda: clock(30)), {'slow': True}); self.assertEqual(self.asked, [])

    def test_the_list_is_no_proof_for_a_file_that_was_sent_twice(self):
        for again, done in (({'/backup/D/2000': 0}, ['new']), ({'/backup/D/2000': 1}, []), ({}, [])):
            ledger = {'server': {'seen': 1000}, 'receipts': {'new': self.scope(2000)}}
            self.assertEqual(self.shown(ledger, dict(self.said(9, _2000=10), again=again))[0]['receipts'], done)

    def test_a_receipt_the_list_keeps_waiting_is_compared_with_the_drive(self):
        def scope(at, files=10, masks=(), **more):
            r = self.scope(at, 0, files, asked=True, bytes=100, **more)
            r['start'] = {'source_paths': {f'D/{at}': {'path': f'/srv/{at}', 'masks': list(masks)}}}
            return r
        ledger = {'server': {'seen': 2500}, 'receipts': {
            'more': scope(2001, 11), 'first': scope(2000), 'masked': scope(2003, masks=['x']), 'huge': scope(2002, M.IN_TURNS + 1), 'huge too': scope(2004, M.IN_TURNS + 2),
            'unseen': scope(2600), 'no size': scope(2008), 'early': scope(2005, 12, listed=15)}}
        del ledger['receipts']['no size']['bytes']
        first, notes, now = ledger['receipts']['first'], [], [90000]
        def question(after=M.ASK_AGAIN_S, **turns):
            now[0] += after; notes.clear()
            with mock.patch.object(M, 'ask_server', return_value=dict(self.said(9), turns={k.replace('_', ' '): v for k, v in turns.items()})) as asked, mock.patch.object(M, 'SIZES_FROM', 2008):
                done = sorted(M.shown_by_server(cfg(), ledger, now[0], notes, [])['receipts'])
            self.assertEqual(len(asked.call_args_list[0][0]), 6)                                       # the question that all wait for is asked first, without them
            return done, asked.call_args[0][6] if asked.call_count > 1 else {}
        none, asked = question(first={'mark': 'm', 'done': 7, 'of': [10, 100], 'lacks': None})
        self.assertEqual((none, list(asked)), ([], ['first', 'unseen', 'more', 'early', 'huge']))     # the smallest first, one huge one; counted with too many files: again
        self.assertEqual(asked['first'], [[['/backup/D/2000', '/srv/2000']], 10, 0, 0])
        self.assertIn('compared with the drive 7 so far', notes[0])
        none, asked = question(first={'mark': 'm', 'done': 9, 'of': [10, 100], 'lacks': None}, more=None, huge={'mark': 'h', 'done': 500, 'of': [M.IN_TURNS + 1, 9], 'lacks': None}, early={'mark': 'e', 'done': 3, 'of': [12, 100], 'lacks': '/backup/D/2005/x'})
        self.assertEqual((none, list(asked), asked['first'][2:]), ([], ['first', 'unseen', 'more', 'early', 'huge'], ['m', 7]))      # there was no time for the huge one
        done, asked = question(first={'mark': 'm', 'done': 10, 'of': [10, 103], 'lacks': None})                # the index had a file with 0 bytes
        self.assertEqual((done, list(asked), first['listed']), (['first'], ['first', 'unseen', 'huge too'], 10))    # the others rest
        self.assertEqual(notes[1], '1 of these changed on the drive since the run, request again: D/2001')
        self.assertEqual(list(question(M.TURNS_AGAIN_S, unseen={'slow': True})[1]), ['unseen', 'more', 'early', 'huge too'])
        self.assertEqual(list(question()[1]), ['more', 'early', 'huge too'])                           # a slow drive: it rests too, and keeps how far it was
        self.assertEqual(ledger['server']['said'], {})

    def test_what_the_index_says_of_a_folder(self):
        import sqlite3
        db = sqlite3.connect(':memory:'); db.text_factory = bytes
        db.execute('create table ibfolder (DIRID integer primary key, NAME text)'); db.execute('create table ibfile (DIRID integer, NAME text, FILE_SIZE integer)')
        for n, (folder, *sizes) in enumerate([('/backup/D/a/', 5, 6), ('/backup/D/a/é/', 7), ('/backup/D/a b/', 100), ('/backup/D/', 1000), ('/backup/D/a0/', 1)]):
            db.execute('insert into ibfolder values (?, ?)', (n, f"'{folder}'"))
            db.executemany('insert into ibfile values (?, ?, ?)', [(n, f"'{i}'", size) for i, size in enumerate(sizes)])
        self.assertEqual([self.S.indexed(db, f) for f in ('/backup/D/a', '/backup/D', '/backup/none')], [[3, 18], [6, 1119], [0, 0]])
        refused = ['/backup/D/a/é/0', '/backup/D/a b/0', '/backup/D/a/9']                    # in it, beside it, and not in the index at all
        self.assertEqual(self.S.indexed(db, '/backup/D/a', refused), [2, 11])

    def test_every_question_without_an_answer_is_asked_once_more(self):
        chosen = {b'/backup/H/%d' % i: (1798736635, None, '9 bytes') for i in range(4)}
        said = {b'/backup/H/0': [self.FILE.format('2026/12/31 17:03:55', 9)], b'/backup/H/1': ['', self.FILE.format('2026/12/31 17:03:55', 9)],
                b'/backup/H/2': [self.NONE], b'/backup/H/3': ['', ''], b'/backup/a': ['<item files_count="7"/><item size="70 bytes"/>'], b'/backup/b': ['', '']}
        names = list(chosen)
        self.assertEqual(self.S.questions([50, 0, 3], [names[:3], [], names[1:]], chosen, ['/backup/a', '/backup/b'], lambda path: said[path].pop(0)),
                         {'windows': [{'sent': 50, 'asked': 3, 'shown': 2, 'unanswered': 0, 'absent': ['/backup/H/2']},
                                      {'sent': 0, 'asked': 0, 'shown': 0, 'unanswered': 0, 'absent': []},
                                      {'sent': 3, 'asked': 3, 'shown': 1, 'unanswered': 1, 'absent': ['/backup/H/2']}],
                          'listed': {'/backup/a': [7, 70], '/backup/b': None}})

    def test_what_the_script_answers(self):
        good = '{"windows": [{"sent": 3}, {"sent": 0}], "listed": {}, "indexed": {}}'
        for done, want in (((0, good, ''), {'listed': {}}), ((1, '', 'Traceback\nValueError: 0 answers for this device'), {'fault': 'ValueError: 0 answers for this device'}),
                           ((0, 'x', ''), {'fault': 'x'}), ((0, '{"windows": [{}], "listed": {}}', ''), {'fault': '{"windows": [{}], "listed": {}}'}), ((255, '', ''), {'fault': 'ended with 255'})):
            with mock.patch.object(M, 'run', return_value=done) as ran:
                found = ASK_SERVER(cfg(), 100, [200, 300], ['/backup/a b'], ['/backup/a b/c'], {'/backup/a b': '/srv/a b'}, {'scope': [[['/backup/c', '/srv/c']], 5, 0, 0]})
            self.assertEqual({k: found.get(k) for k in want}, want)
            self.assertEqual(ran.call_args[0][1][-2], M.NAME)
            self.assertEqual(__import__('json').loads(ran.call_args[0][1][-1]), {'since': 100, 'untils': [200, 300], 'folders': ['/backup/a b'], 'refused': ['/backup/a b/c'],
                                                                                 'places': {'/backup/a b': '/srv/a b'}, 'turns': {'scope': [[['/backup/c', '/srv/c']], 5, 0, 0]}})

    @staticmethod
    def scope(at, backed_up=5, present=5, **more):
        return dict({'completed_at': at, 'success': {'backed_up': backed_up, 'present': present}, 'start': {'source_paths': {f'D/{at}': {}}}}, **more)

    def shown(self, ledger, answer=None, now=5000):
        asked, notes, problems = [], [], []
        def ask(_cfg, since, untils, folders, refused, _places, turns={}):
            if turns:
                return {'fault': 'not now'}
            asked.append((since, untils, folders) + ((refused,) if refused else ())); return answer
        with mock.patch.object(M, 'ask_server', ask):
            out = M.shown_by_server({}, ledger, now, notes, problems)
        return {kind: sorted(rows) for kind, rows in out.items()}, asked, notes, problems

    @staticmethod
    def said(*shown, sent=9, indexed=None, **counts):
        """What the server says; _2000=9 is a list of 9 files of 10 bytes in the folder of the scope that ended at 2000."""
        return {'windows': [{'sent': sent, 'asked': min(sent, 9), 'shown': n, 'unanswered': 0, 'absent': ['/backup/H/f'][:sent - n]} for n in shown],
                'listed': {f'/backup/D/{k[1:]}': n if isinstance(n, list) else n if n is None else [n, 10 * n] for k, n in counts.items()},
                'indexed': {f'/backup/D/{k[1:]}': n for k, n in (indexed or {}).items()}, 'again': {f'/backup/D/{k[1:]}': 0 for k in counts}}

    def test_a_receipt_waits_for_the_count_and_a_pass_for_the_sample(self):
        ledger = {'server': {'seen': 1000}, 'receipts': {'old': self.scope(900, listed=10), 'new': self.scope(2000)}, 'passes': {'home': self.scope(3000)}}
        out, asked, notes, problems = self.shown(ledger, self.said(9, 9, _2000=9))
        self.assertEqual((out, asked), ({'receipts': ['old'], 'passes': ['home']}, [(1000, [2000, 3000], ['/backup/D/2000'])]))
        self.assertEqual((ledger['server']['seen'], sorted(ledger['receipts']), problems), (3000, ['new', 'old'], []))     # the ledger keeps it: the queue goes on
        self.assertEqual((len(notes), notes[0].split(': ')[1]), (1, 'D/2000 9 of 10'))
        self.assertEqual((self.shown(ledger, now=5100)[1], self.shown(ledger, now=5100)[2]), ([], notes))                # not asked again at once
        for now, n, there in ((9000, None, []), (13000, 0, []), (18000, 10, ['new'])):
            out, asked, notes, problems = self.shown(ledger, self.said(0, sent=0, _2000=n), now=now)
            self.assertEqual((out['receipts'], asked, len(notes)), (sorted(there + ['old']), [(3000, [3000], ['/backup/D/2000'])], not there))
        self.assertEqual((ledger['receipts']['new']['listed'], ledger['server']['lists']), (10, {}))
        self.assertEqual(self.shown(ledger, now=99000)[1:], ([], [], []))                                                 # nothing left to ask
        self.assertNotIn('bytes', ledger['receipts']['new'])                                                              # the index had gone on to another scope
        ledger['receipts']['new'] = self.scope(98000)                                                                     # a new run of the scope is asked for anew
        self.assertEqual(self.shown(ledger, self.said(9, _98000=99), now=99000)[0]['receipts'], ['old'])              # with files of an earlier run the count says nothing
        self.assertEqual(self.shown(ledger, self.said(0, sent=0, _98000=10), now=199000)[0]['receipts'], ['new', 'old'])

    def test_a_receipt_needs_the_bytes_too(self):
        """3 Dec 2026: 513,033 files, all SUCCESS, and of a video the server had the name alone."""
        ledger = {'receipts': {'a': self.scope(2000)}}
        out, _asked, notes, _problems = self.shown(ledger, self.said(9, indexed={'_2000': [10, 5000]}, _2000=[10, 4000]))
        self.assertEqual((out['receipts'], ledger['receipts']['a']['bytes'], notes[0].split(': ')[1]), ([], 5000, 'D/2000 10 of 10, 4,000 of 5,000 bytes'))
        out = self.shown(ledger, self.said(0, sent=0, indexed={'_2000': [10, 1]}, _2000=[12, 4999]), now=9000)[0]       # what the index said first stands
        self.assertEqual((out['receipts'], ledger['receipts']['a']['bytes']), ([], 5000))
        self.assertEqual(self.shown(ledger, self.said(0, sent=0, _2000=[10, 5000]), now=19000)[0]['receipts'], ['a'])
        other = {'receipts': {'a': self.scope(2000)}}                                                                     # not that run's files: no bytes from it
        self.assertEqual(self.shown(other, self.said(9, indexed={'_2000': [7, 5000]}, _2000=[10, 1]))[0]['receipts'], ['a'])
        refused = {'receipts': {'a': self.scope(2000)}}                                                                   # IDrive does not take one file, and the config accepts it
        refused['receipts']['a']['success']['accepted_failures'] = [{'path': '/backup/D/2000/long', 'reason': 'file name too long'}]
        self.assertEqual(self.shown(refused, self.said(9, indexed={'_2000': [10, 5000]}, _2000=[10, 4000]))[:2],
                         ({'receipts': [], 'passes': []}, [(0, [2000], ['/backup/D/2000'], ['/backup/D/2000/long'])]))

    def test_a_size_that_nobody_noted_proves_nothing(self):
        """The index knows a run's files until the next one starts, which is minutes later: the pause between two questions
        is not kept for a run that has just ended, and without a size its receipt does not count."""
        end = M.SIZES_FROM + 100
        ledger = {'server': {'seen': end - 1, 'ask_after': end + 900}, 'receipts': {'a': self.scope(end)}}
        whole = {f'_{end}': [10, 5000]}
        out, asked, notes, _problems = self.shown(ledger, {'fault': 'timed out'}, now=end + 5)
        self.assertEqual((out['receipts'], len(asked)), ([], 1))
        out, asked, notes, _problems = self.shown(ledger, self.said(9, indexed=whole, **{f'_{end}': [0, 0]}), now=end + 10)      # asked again at once
        self.assertEqual((out['receipts'], len(asked), ledger['receipts']['a']['bytes']), ([], 1, 5000))
        self.assertEqual(self.shown(ledger, now=end + 15)[1], [])                                                         # noted: now the pause holds
        self.assertEqual(self.shown(ledger, self.said(0, sent=0, **{f'_{end}': [10, 5000]}), now=end + 2000)[0]['receipts'], ['a'])
        late = {'receipts': {'a': self.scope(end)}}
        for now in (end + 5, end + 5000):
            out, asked, notes, _problems = self.shown(late, self.said(9, indexed={f'_{end}': [3, 7]}, **{f'_{end}': [10, 5000]}), now=now)
            self.assertEqual((out['receipts'], len(asked)), ([], 1))
            self.assertIn('was not noted while the index knew it, request it again', notes[0])
        self.assertEqual(self.shown(late, now=end + 5005)[1], [])

    def test_what_the_server_does_not_have_is_a_problem_a_day_after_it_said_so(self):
        day = 24 * 3600
        for answer in (self.said(8, 9), dict(self.said(), windows=[dict(self.said(0)['windows'][0], asked=0)] * 2),       # the last two: sent, says
                       self.said(0, 0, sent=0)):                                                                          # the run, and no log of it
            ledger = {'receipts': {'a': self.scope(2000, listed=10)}, 'passes': {'h': self.scope(3000)}}
            for now, noted, red in ((9 * day, 1, 0), (9 * day + 80000, 1, 0), (10 * day + 60, 0, 1)):                     # old scopes, asked for the first time
                out, asked, notes, problems = self.shown(ledger, answer, now=now)
                self.assertEqual((out, asked, len(notes), len(problems)), ({'receipts': [], 'passes': []}, [(0, [2000, 3000], [])], noted, red))
        ledger = {'receipts': {'a': self.scope(2000, listed=10)}, 'passes': {'h': self.scope(3000)}}
        out, _asked, notes, problems = self.shown(ledger, self.said(9, 8))                                                # up to the first that lacks a file
        self.assertEqual((out, ledger['server']['seen'], problems), ({'receipts': ['a'], 'passes': []}, 2000, []))
        self.assertIn('does not have what was sent since 01 Jan 00:33Z; 1 finished scope wait: 8 of 9 files asked for, 9 sent; not there: /backup/H/f', notes[0])
        self.assertEqual((self.shown(ledger, self.said(9), now=9000)[0]['passes'], ledger['server'].get('lacks_since')), (['h'], None))
        idle = {'receipts': {}, 'passes': {'h': self.scope(3000, backed_up=0)}}
        self.assertEqual(self.shown(idle, self.said(0, sent=0))[0]['passes'], ['h'])                                      # a run that had nothing to send

    def test_a_vm_that_is_off_says_nothing_about_the_server(self):
        """1 Jan 2027: on a laptop whose VM runs in one window a night, the first check made a problem of six old receipts at once."""
        ledger = {'receipts': {'a': self.scope(2000)}}
        for now in (5000, 9 * 24 * 3600):
            out, _asked, notes, problems = self.shown(ledger, {'fault': 'instance is stopped'}, now=now)
            self.assertEqual((out['receipts'], len(notes), problems), ([], 1, []))
            self.assertIn('could not be asked', notes[0])
        self.assertEqual(self.shown(ledger, self.said(9, _2000=10), now=now + 1200)[0]['receipts'], ['a'])

    def test_a_vm_that_is_off_is_started_for_a_question_that_is_due(self):
        """2 Jan 2027: nothing was due on the laptop, so its VM stayed off in its window and six receipts waited for good."""
        said = self.said(9, _2000=10)
        for ledger, now, asleep, want in (({'receipts': {'a': self.scope(2000)}}, 5000, True, ['wake', 'ask']),
                                          ({'receipts': {'a': self.scope(2000)}}, 5000, False, ['ask']),
                                          ({'receipts': {'a': self.scope(2000)}, 'server': {'ask_after': 6000}}, 5000, True, []),
                                          ({'receipts': {'a': self.scope(2000, listed=10)}, 'server': {'seen': 2000}}, 5000, True, [])):
            did = []
            with mock.patch.object(M, 'wake', lambda _cfg: did.append('wake')), \
                    mock.patch.object(M, 'ask_server', lambda *_a: did.append('ask') or said):
                M.shown_by_server(cfg(), ledger, now, [], [], asleep)
            self.assertEqual(did, want)

    def test_waking_waits_for_the_container_and_gives_up_in_the_end(self):
        for up, looked in (([False, None, True], 3), ([False] * 99, 24)):
            with mock.patch.object(M, 'run', return_value=(0, '', '')) as ran, mock.patch.object(M, 'time', types.SimpleNamespace(sleep=lambda _s: None)), \
                    mock.patch.object(M, 'container', side_effect=[(u, None) for u in up]) as container:
                M.wake(cfg())
            self.assertEqual((ran.call_args[0][1], container.call_count), (['limactl', 'start', '--tty=false', 'v'], looked))

    def test_a_cycle_keeps_a_scope_to_itself_until_the_server_has_it(self):
        run_cycle = WholePass().run_cycle
        with mock.patch.object(M, 'ask_server', return_value=self.said(0)):
            result, ledger = run_cycle(WholePass.RUN, 1000)
        self.assertEqual((list(ledger['receipts']), result['scope_receipts'], result['cycle']['receipts'], result['held']), (['home'], [], {}, {}))
        self.assertIn('does not have what was sent', ' '.join(result['notes']))
        with mock.patch.object(M, 'shown_by_server', shows_all):
            result, _ledger = run_cycle(WholePass.RUN, 1000)
        self.assertEqual((len(result['scope_receipts']), result['held']), (1, {'A': 100002}))


class WholePass(unittest.TestCase):
    """30 Dec 2026: a run over a whole drive or home lasts a day or more, and files come and go meanwhile, so its count
    can never be exact. It earned nothing and was scanned again, three times, while the next in the queue had no turn at all."""

    def run_cycle(self, last, count, *, after=30 * 3600, whole=True, requests=None, batches=True, storage=None, phase_name='home', problems=(), compared=None, leave=0, ended=None, masked=(), began=(), accept=(), before=None, change=lambda data: None):
        import tempfile, json
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'data/part').mkdir(parents=True); (root / 'other').mkdir(); state = root / 'state'; state.mkdir()
            path = str(root / 'data') if whole else str(root / 'data/part')
            for name in began:
                (root / 'data' / name).mkdir(parents=True)
            base = cfg(sources=[{'name': 'A', 'path': str(root / 'data'), 'mask': [{'path': m, 'why': 'x'} for m in masked]}, {'name': 'B', 'path': str(root / 'other')}],
                       scope_verified_requests=True, bulk_leaves_free=leave, accept_failed=list(accept),
                       priority_batches=[{'name': 'home', 'paths': [path]}] if batches else [])
            phase = M.priority_config(base, {'paths': [path]}); sources = M.plan(phase); spec = M.spec_hash(phase, sources)
            start = {'at': 100000, 'spec': spec, 'sources': [sources[0]['name']],
                     'source_paths': {sources[0]['name']: {'path': path, 'masks': sources[0]['masks']}}}
            change(root / 'data')
            last = dict({'epoch': 100002, 'status': 'Success', 'failed': 0}, **last)
            good = last if last['status'] == 'Success' and not last['failed'] else before
            seen = {'running': False, 'last_start': start, 'last': last, 'last_success': good, 'spec': spec,
                    'storage': storage, 'problems': list(problems), 'actions': []}
            (state / 'cycle.json').write_text(json.dumps(dict({'phase': phase_name, 'phase_config': phase, 'receipts': {}},
                                                              **({'ended': ended} if ended else {}))))
            if requests:
                (state / 'priority-requests.json').write_text(json.dumps({str(root / k): v for k, v in requests.items()}))
            with mock.patch.object(M, 'STATE', state), mock.patch.object(M.time, 'time', return_value=100000 + after), \
                    mock.patch.object(M, 'tick', side_effect=[seen, {'running': True, 'held': {'A': 1}}]), \
                    mock.patch.object(M, 'compare_with_index', return_value=compared), \
                    mock.patch.object(M, 'exec_', return_value=(0, str(count), '')):
                result = M.cycle(base)
            return result, json.loads((state / 'cycle.json').read_text())

    RUN = {'considered': 1000, 'backed_up': 300, 'present': 700}

    @staticmethod
    def found(files, newer=0, older=0, gone=0, unlisted=0):
        return {'unlisted': unlisted, 'files': files, 'held': files - newer - older - gone, 'newer': newer, 'older': older, 'gone': gone, 'older_files': []}

    def test_a_difference_the_index_explains_is_a_pass_whatever_its_size(self):
        _result, ledger = self.run_cycle(self.RUN, 0, compared=self.found(1400, newer=400))
        self.assertEqual((ledger['passes']['home']['difference'], ledger['passes']['home']['compared']['older']), (400, 0))

    def test_new_files_do_not_hide_a_few_missed_ones_nor_excuse_many(self):
        _result, ledger = self.run_cycle(self.RUN, 0, compared=self.found(1405, newer=400, older=5))
        self.assertEqual((ledger['passes']['home']['compared']['older'], ledger['receipts']), (5, {}))
        for found in (self.found(1420, newer=400, older=20), self.found(980, newer=100)):
            self.assertNotIn('passes', self.run_cycle(self.RUN, 0, compared=found)[1])

    def test_a_masked_folder_that_went_during_the_run_does_not_spoil_it(self):
        """A build folder in a home comes and goes; a run of two days must not be thrown away because one was tidied up."""
        went = dict(masked=['build', 'kept'], began=['build', 'kept'])
        for change, counts in ((lambda d: (d / 'build').rmdir(), True), (lambda d: None, True),
                               (lambda d: (d / 'part').rename(d / 'other'), True),
                               (lambda d: ((d / 'build').rmdir(), (d / 'build').write_text('')), False)):   # not a folder: sent, or not?
            _result, ledger = self.run_cycle(self.RUN, 1000, change=change, **went)
            self.assertEqual('home' in ledger['receipts'], counts)
        # One that came during the run was not masked, and its files may have been sent: the run is not this scope's.
        _result, ledger = self.run_cycle(self.RUN, 1000, masked=['build'], change=lambda d: (d / 'build').mkdir())
        self.assertEqual((ledger['receipts'], ledger.get('passes')), ({}, None))

    def test_a_mask_taken_out_of_the_config_is_not_one_that_went(self):
        source = {'name': 'A', 'path': '/data', 'masks': []}
        then = dict(source, masks=['build'])
        for asked, same in ((['build'], True), ([], False)):
            c = cfg(sources=[{'name': 'A', 'path': '/data', 'mask': asked}])
            start = {'spec': M.spec_hash(c, [then]), 'source_paths': {'A': {'path': '/data', 'masks': ['build']}}}
            self.assertEqual(M.spec_as_started(c, [source], start) == start['spec'], same)
        start['source_paths']['A']['path'] = '/elsewhere'
        self.assertNotEqual(M.spec_as_started(c, [source], start), start['spec'])
        self.assertEqual(M.spec_as_started(c, [source], {}), M.spec_hash(c, [source]))

    def test_far_too_many_missing_files_are_named_by_folder(self):
        result, ledger = self.run_cycle(self.RUN, 1000, compared={'many': True, 'older': 9, 'older_places': [['/backup/A/x', 9]]})
        self.assertIn('most in /backup/A/x (9)', result['notes'][0])
        self.assertEqual(ledger['ended']['many']['older'], 9)
        self.assertNotIn('passes', ledger)
        self.assertNotIn('compared', ledger['ended'])
        # The next look at the same finished run finds that answer instead of asking again: still no pass, and no fault.
        _result, again = self.run_cycle(self.RUN, 1000, compared=self.found(1400, newer=400), ended=ledger['ended'])
        self.assertEqual((again.get('passes'), again['receipts'], again['ended']['many']['older']), (None, {}, 9))

    def test_the_general_run_waits_when_idrive_does_not_say_how_much_room_is_left(self):
        # 31 Dec 2026, on a laptop: the client gave no answer as a batch ended; no figure counted as room enough, and the general
        # run went on for 47 minutes with less free than the config keeps for the batches.
        result, ledger = self.run_cycle(self.RUN, 1000, leave=0.1)
        self.assertIn('did not say', ' '.join(result['notes']))
        self.assertNotIn('started backup', result['actions'])
        self.assertFalse(result.get('running'))
        roomy = self.run_cycle(self.RUN, 1000, leave=0.1, storage={'used_gb': 100.0, 'total_gb': 1000.0})[0]
        self.assertTrue(roomy.get('running'))

    def test_a_folder_that_cannot_be_listed_is_named_and_does_not_hold_the_queue(self):
        shut = dict(self.found(1000, unlisted=1), unlisted_folders=["find: '/backup/H/private': Permission denied"])
        result, ledger = self.run_cycle(self.RUN, 0, compared=shut)
        self.assertEqual((ledger['receipts'], ledger['passes']['home']['compared']['unlisted']), ({}, 1))
        self.assertIn('/backup/H/private', result['notes'][0])
        self.assertNotIn('passes', self.run_cycle(self.RUN, 0, compared=self.found(1400, newer=400, unlisted=1))[1])

    def test_a_drive_that_dropped_out_half_way_is_no_pass(self):
        self.assertNotIn('passes', self.run_cycle(self.RUN, 0, compared=self.found(400))[1])

    def test_a_pass_names_the_files_that_failed(self):
        failed = [{'path': '/backup/A/bad', 'reason': 'name too long'}]
        run = {'status': 'Success*', 'considered': 1000, 'backed_up': 300, 'present': 699, 'failed': 1, 'failures': failed}
        _result, ledger = self.run_cycle(run, 1003)
        self.assertEqual((ledger['passes']['home']['failed'], ledger['passes']['home']['failures']), (1, failed))

    def test_a_summary_that_leaves_out_files_its_log_names_as_failed(self):
        """31 Dec 2026, a run of 33 hours: 72 failed by its summary, 166 by its other totals. It was about to be scanned again."""
        run = {'status': 'Success*', 'considered': 1000, 'backed_up': 300, 'present': 694, 'failed': 2}
        _result, ledger = self.run_cycle(dict(run, failed_named=40), 1003)
        self.assertEqual((ledger['passes']['home']['failed'], ledger['receipts']), (6, {}))
        for why, more in (('the log names too few', {'failed_named': 5}), ('no names at all', {}), ('more than 1 in 100', {'present': 680, 'failed_named': 40}),
                          ('fewer than the summary says', {'present': 699, 'failed_named': 40})):
            self.assertNotIn('passes', self.run_cycle(dict(run, **more), 1003)[1], why)

    ODD = {'status': 'Failure', 'considered': 1000, 'backed_up': 300, 'present': 699, 'failed': -158, 'failed_named': 1,
           'failures': [{'path': '/backup/A/Icon\r', 'reason': ''}]}

    def test_a_failed_count_below_zero_leaves_the_verdict_to_the_index(self):
        """1 Jan 2027, this Mac's home: "Files failed to backup : -158" and status Failure, with one file refused by the other
        totals. Files of its batches had gone before their turn. In a home in use that can come back with every run."""
        icon = dict(self.found(1401, newer=400, older=1), older_files=['/backup/A/Icon\r'])
        _result, ledger = self.run_cycle(self.ODD, 0, compared=icon, accept=['/Icon\r$'])
        home = ledger['passes']['home']
        self.assertEqual((home['failed'], home['compared']['older'], home['compared']['accepted'], ledger['receipts']), (1, 0, 1, {}))
        # The last run that did count is another one, with a refused file of its own: that list says nothing about this run.
        other = {'epoch': 90000, 'status': 'Success', 'failed': 0, 'accepted_failures': [{'path': '/backup/B/long.js', 'reason': 'x'}]}
        _result, ledger = self.run_cycle(self.ODD, 0, compared=icon, accept=['/Icon\r$'], before=other)
        self.assertEqual((ledger['passes']['home']['compared']['older'], ledger['receipts']), (0, {}))
        # The run it was written for had also passed over 165 files without a word: that one has to be repeated.
        for why, found in (('a missed file', dict(icon, older=2, older_files=['/backup/A/Icon\r', '/backup/A/b'])),
                           ('more missed than named', dict(icon, older=166)), ('a folder nobody could list', dict(icon, unlisted=1)), ('no answer', None)):
            self.assertNotIn('passes', self.run_cycle(self.ODD, 1000, compared=found, accept=['/Icon\r$'])[1], why)
        self.assertNotIn('passes', self.run_cycle(self.ODD, 0, compared=icon)[1], 'a refused file that nobody accepted')
        for why, more in (('a failure with a real count', {'failed': 1}), ('more than 1 in 100', {'present': 600, 'failed_named': 100}), ('the log names none', {'failed_named': 0})):
            self.assertNotIn('passes', self.run_cycle(dict(self.ODD, **more), 0, compared=icon, accept=['/Icon\r$'])[1], why)

    def test_a_short_run_that_left_nothing_out_is_a_pass(self):
        """The second run over a home sends little and can end within two hours. Its count is never exact, so without this it
        was repeated twice more and then set aside for a day, although the index said that nothing was missing."""
        icon = dict(self.found(1401, newer=400, older=1), older_files=['/backup/A/Icon\r'])
        for run, found in ((self.RUN, self.found(1400, newer=400)), (dict(self.ODD, status='Success*', failed=1), icon), (self.ODD, icon)):
            _result, ledger = self.run_cycle(run, 0, after=3600, compared=found, accept=['/Icon\r$'])
            self.assertEqual((list(ledger['passes']), ledger['receipts']), (['home'], {}))
        for found in (self.found(1405, newer=400, older=5), self.found(1400, newer=400, unlisted=1), None):
            self.assertNotIn('passes', self.run_cycle(self.RUN, 1003, after=3600, compared=found)[1])

    def test_a_count_below_zero_is_read_as_one(self):
        text = '[FAILED] [/backup/A/Icon]\nFiles considered for backup : 10\nFiles failed to backup : -158\n'
        row = M.parse_runs(['1798734563_Failure_Manual'], lambda name: text)[0]
        self.assertEqual((row['failed'], row['failed_named']), (-158, 1))

    def test_files_the_log_says_were_sent_do_not_make_a_receipt(self):
        found = dict(self.found(1000, older=4), older=0, sent=4)
        _result, ledger = self.run_cycle(self.RUN, 0, compared=found)
        self.assertEqual((ledger['receipts'], ledger['passes']['home']['compared']['sent']), ({}, 4))

    def test_equal_totals_that_hide_a_missed_file_earn_no_receipt(self):
        result, ledger = self.run_cycle(self.RUN, 0, compared=self.found(1000, newer=1, older=1))
        self.assertEqual(ledger['receipts'], {})
        self.assertEqual(ledger['passes']['home']['compared']['older'], 1)
        self.assertIn('does not hold 1 files', result['notes'][0])
        for missing in ('newer', 'gone'):       # a missed file whose date changed, behind one that came and went
            self.assertEqual(self.run_cycle(self.RUN, 0, compared=self.found(1000, **{missing: 1}))[1]['receipts'], {})
        _result, ledger = self.run_cycle(self.RUN, 0, compared=self.found(1000))
        self.assertIn('home', ledger['receipts'])

    def test_a_file_idrive_cannot_store_is_not_a_missed_one(self):
        found = dict(self.found(1000, older=2), older_files=['/backup/A/Icon', '/backup/A/lost'])
        out = M.without_accepted(found, [{'path': '/backup/A/Icon'}])
        self.assertEqual((out['older'], out['accepted'], out['older_files']), (1, 1, ['/backup/A/lost']))

    def test_a_drive_too_slow_to_list_still_lets_the_queue_move_on(self):
        _result, ledger = self.run_cycle(self.RUN, 'error', compared={'slow': True})
        self.assertEqual((ledger['passes']['home']['files_on_disk'], ledger['passes']['home']['difference']), (None, None))
        self.assertEqual((ledger['receipts'], ledger['phase']), ({}, 'bulk'))

    def test_a_folder_is_never_judged_by_the_index(self):
        _result, ledger = self.run_cycle(self.RUN, 1000, whole=False, compared=self.found(1000, older=1))
        self.assertIn('home', ledger['receipts'])       # the plain count, as before

    def test_a_long_run_over_a_whole_source_moves_the_queue_on_without_a_receipt(self):
        result, ledger = self.run_cycle(self.RUN, 1007)
        self.assertEqual(ledger['receipts'], {})
        self.assertEqual(ledger['passes']['home']['difference'], 7)
        self.assertEqual(ledger.get('attempts'), {})
        self.assertEqual(result['cycle']['phase'], 'bulk')
        self.assertEqual((result['held'], result['scope_receipts'], result['problems']), ({}, [], []))
        self.assertEqual(result['passes'][0]['difference'], 7)

    def test_an_exact_count_still_earns_the_receipt_and_no_pass(self):
        _result, ledger = self.run_cycle(self.RUN, 1000)
        self.assertEqual(ledger['receipts']['home']['coverage']['gap'], 0)
        self.assertNotIn('passes', ledger)

    def test_files_that_vanished_during_the_run_are_recorded(self):
        run = {'status': 'Success*', 'considered': 1000, 'backed_up': 300, 'present': 695, 'failed': 5}
        _result, ledger = self.run_cycle(run, 998)
        self.assertEqual((ledger['passes']['home']['failed'], ledger['passes']['home']['difference']), (5, -2))

    def test_what_is_not_a_pass(self):
        lost = {'status': 'Success*', 'considered': 1000, 'backed_up': 300, 'present': 680, 'failed': 20}
        for why, run, count, more in [
                ('too many files missing', self.RUN, 1011, {}), ('too many gone', self.RUN, 989, {}),
                ('too many failed', lost, 1000, {}), ('a failed run', dict(self.RUN, status='Failure'), 1003, {}),
                ('counts that do not add up', dict(self.RUN, present=600), 1003, {}),
                ('a short run: try again for an exact count', self.RUN, 1003, {'after': 3600}),
                ('a folder, which must be exact', self.RUN, 1003, {'whole': False}),
                ('the files could not be counted', self.RUN, 'error', {}),
                ('far too many are not held', self.RUN, 1000, {'compared': {'many': True}}),
                ('files from before the run are missing, and many', self.RUN, 0, {'compared': self.found(1100, older=3)}),
                ('a source was missing', self.RUN, 1003, {'problems': ['A missing or unopenable']})]:
            _result, ledger = self.run_cycle(run, count, **more)
            self.assertNotIn('passes', ledger, why)
            self.assertEqual(ledger['receipts'], {}, why)
            self.assertEqual(ledger['phase'], 'home', why)

    def test_a_requested_whole_source_comes_after_the_batches_and_before_bulk(self):
        c = cfg(sources=[{'name': 'A', 'path': '/data'}, {'name': 'H', 'path': '/home'}], scope_verified_requests=True,
                priority_batches=[{'name': 'daily', 'paths': ['/data/daily']}],
                _priority_requests={'/home': 50, '/data/folder': 60})
        done = lambda path, at: {'completed_at': at, 'paths': [path], 'start': {'at': at - 5}}
        rid = lambda p: 'verified-offload-' + M.hashlib.sha256(p.encode()).hexdigest()[:16]
        ledger = {'receipts': {}}
        self.assertEqual(M.cycle_choice(c, ledger, 1000)[0], rid('/data/folder'))
        ledger['receipts'][rid('/data/folder')] = done('/data/folder', 1000)
        self.assertEqual(M.cycle_choice(c, ledger, 1000)[0], 'daily')
        ledger['receipts']['daily'] = done('/data/daily', 1000)
        self.assertEqual(M.cycle_choice(c, ledger, 1000)[0], rid('/home'))
        ledger['passes'] = {rid('/home'): done('/home', 1000)}
        self.assertEqual(M.cycle_choice(c, ledger, 1000)[0], 'bulk')
        c['_priority_requests']['/home'] = 1001                      # asked for again
        self.assertEqual(M.cycle_choice(c, ledger, 1002)[0], rid('/home'))

    def test_whole_drives_take_turns_whether_or_not_their_run_counted(self):
        """31 Dec 2026: a drive whose two-day run got no result stood ahead of a home that had never had a run."""
        rid = 'verified-offload-' + M.hashlib.sha256(b'/home').hexdigest()[:16]
        c = cfg(sources=[{'name': 'A', 'path': '/data'}, {'name': 'B', 'path': '/more'}, {'name': 'H', 'path': '/home'}],
                scope_verified_requests=True, _priority_requests={'/home': 50},
                priority_batches=[{'name': 'a', 'paths': ['/data']}, {'name': 'b', 'paths': ['/more']}, {'name': 'daily', 'paths': ['/data/daily']}])
        now, ledger = 500_000, {'receipts': {}}
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'daily')             # a small batch first, wherever it is listed
        ledger['receipts']['daily'] = {'completed_at': now, 'paths': ['/data/daily'], 'start': {'at': now - 5}}
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'a')                 # none has run: as listed
        ledger['attempts'] = {'a': [100]}
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'b')
        ledger['attempts']['b'] = [200]
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], rid)
        ledger['attempts'][rid] = [300]
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'a')                 # and round again
        ledger['gave_up'] = {'a': now - M.GIVE_UP_FOR_S}                         # set aside, and back a day later
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'b')
        ledger['passes'] = {'b': {'completed_at': now - 90_000, 'paths': ['/more'], 'start': {'at': now - 190_000}}}
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], rid)
        ledger['passes']['b']['start']['at'] = now - 95_000                      # a source that is done within two hours
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'b')                 # keeps its place among the small ones

    def test_folders_on_a_slow_drive_wait_for_the_first_run_of_a_home_elsewhere(self):
        """31 Dec 2026: 24,164 small files on a busy disk, scanned at 55 a minute, stood ahead of a home that had never had a run."""
        rid = lambda p: 'verified-offload-' + M.hashlib.sha256(p.encode()).hexdigest()[:16]
        slow, near = '/Volumes/Slow/folder', '/home/bundle'
        c = cfg(sources=[{'name': 'S', 'path': '/Volumes/Slow'}, {'name': 'H', 'path': '/home'}], scope_verified_requests=True,
                priority_batches=[{'name': 'desk', 'paths': ['/Volumes/Slow/Desktop']}, {'name': 'daily', 'paths': ['/home/daily']},
                                  {'name': 'home', 'paths': ['/home']}, {'name': 'drive', 'paths': ['/Volumes/Slow']}],
                _priority_requests={slow: 50, near: 60})
        now, ledger = 500_000, {'receipts': {}}
        done = lambda path: {'completed_at': now, 'paths': [path], 'start': {'at': now - 5}}
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], rid(slow))           # without the setting: as before
        c['slow_drives'] = ['/Volumes/Slow']
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], rid(near))
        ledger['receipts'][rid(near)] = done(near)
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'daily')
        ledger['receipts']['daily'] = done('/home/daily')
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'home')
        aside = dict(ledger, gave_up={'home': now})                              # a home that was given up holds nobody back
        self.assertEqual(M.cycle_choice(c, aside, now)[0], rid(slow))
        ledger['passes'] = {'home': done('/home')}                               # one finished run, receipt or not
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], rid(slow))
        ledger['receipts'][rid(slow)] = done(slow)
        self.assertEqual(M.cycle_choice(c, ledger, now)[0], 'desk')

    def test_a_folder_that_had_its_own_run_does_not_send_its_drive_again(self):
        c = cfg(sources=[{'name': 'A', 'path': '/data'}], scope_verified_requests=True,
                priority_batches=[{'name': 'drive', 'paths': ['/data']}], _priority_requests={'/data/folder': 900})
        name = 'verified-offload-' + M.hashlib.sha256(b'/data/folder').hexdigest()[:16]
        ledger = {'receipts': {'drive': {'completed_at': 1000, 'paths': ['/data'], 'start': {'at': 500}}}}
        self.assertEqual(M.cycle_choice(c, ledger, 1100)[0], name)
        ledger['receipts'][name] = {'completed_at': 1200, 'paths': ['/data/folder'], 'start': {'at': 1100}}
        self.assertEqual(M.cycle_choice(c, ledger, 1300)[0], 'bulk')
        self.assertEqual(M.cycle_choice(c, ledger, 1000 + 24 * 3600)[0], 'drive')     # its own day comes round
        ledger['receipts'][name]['start']['at'] = 800                                 # a run from before the request
        ledger['gave_up'] = {name: 1250}
        self.assertEqual(M.cycle_choice(c, ledger, 1300)[0], 'drive')                 # not proven alone: as before

    def test_the_general_run_waits_while_idrive_is_nearly_full(self):
        full, roomy = {'used_gb': 9100.0, 'total_gb': 10000.0}, {'used_gb': 8900.0, 'total_gb': 10000.0}
        result, ledger = self.run_cycle(self.RUN, 1000, storage=full, leave=0.1)
        self.assertEqual(ledger['phase'], 'home')
        self.assertTrue(any('900 GB' in n for n in result['notes']))
        self.assertEqual(result['problems'], [])     # proof.py refuses every receipt while a problem it does not know stands
        self.assertEqual(ledger['receipts']['home']['coverage']['gap'], 0)   # what was finished is kept
        self.assertEqual(self.run_cycle(self.RUN, 1000, storage=roomy, leave=0.1)[1]['phase'], 'bulk')

    def test_the_general_run_never_rests_unless_the_config_says_so(self):
        """On a laptop the general run is the home's only backup (30 Dec 2026: a fixed 10% would have ended one)."""
        result, ledger = self.run_cycle(self.RUN, 1000, storage={'used_gb': 9990.0, 'total_gb': 10000.0})
        self.assertEqual(ledger['phase'], 'bulk')
        self.assertFalse(any('general run waits' in n for n in result['notes']))


    def test_a_resting_queue_does_not_count_the_same_run_again(self):
        """Resting, every tick sees the same finished run. Counting millions of files each time would hold the drive, and
        a completion time that keeps moving would never come due again."""
        import tempfile, json
        for count, considered in ((1000, 1000), (1003, 1000), (1500, 1000)):    # a receipt, a pass, neither
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); (root / 'data').mkdir(); state = root / 'state'; state.mkdir()
                base = cfg(sources=[{'name': 'A', 'path': str(root / 'data')}], priority_batches=[{'name': 'home', 'paths': [str(root / 'data')]}], bulk_leaves_free=0.1)
                phase = M.priority_config(base, base['priority_batches'][0]); sources = M.plan(phase); spec = M.spec_hash(phase, sources)
                start = {'at': 100000, 'spec': spec, 'sources': ['A'], 'source_paths': {'A': {'path': str(root / 'data'), 'masks': []}}}
                run = {'epoch': 100002, 'status': 'Success', 'failed': 0, 'considered': considered, 'backed_up': 300, 'present': 700}
                ledger = {'phase': 'home', 'phase_config': phase, 'receipts': {}, 'gave_up': {'home': 108000}}
                (state / 'cycle.json').write_text(json.dumps(ledger))
                counted, ended = [], []
                for now in (109000, 109300, 109600):
                    seen = {'running': False, 'last_start': start, 'last': run, 'last_success': run, 'spec': spec, 'actions': [],
                            'storage': {'used_gb': 9900.0, 'total_gb': 10000.0}, 'problems': []}
                    with mock.patch.object(M, 'STATE', state), mock.patch.object(M.time, 'time', return_value=now), \
                            mock.patch.object(M, 'tick', return_value=seen), \
                            mock.patch.object(M, 'compare_with_index', return_value=None), \
                            mock.patch.object(M, 'count_source_files', side_effect=lambda c: counted.append(now) or count):
                        M.cycle(base)
                    kept = json.loads((state / 'cycle.json').read_text())
                    ended.append([r['home']['completed_at'] for r in (kept['receipts'], kept.get('passes', {})) if r])
                self.assertEqual(counted, [109000], (count, considered))
                self.assertEqual(ended, [[] if count == 1500 else [109000]] * 3)


    def ticks(self, steps, *, whole=True):
        """Run cycle() over one finished run, once per step (now, files on disk, extra observed fields)."""
        import tempfile, json
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'data/part').mkdir(parents=True); state = root / 'state'; state.mkdir()
            path = str(root / 'data') if whole else str(root / 'data/part')
            base = cfg(sources=[{'name': 'A', 'path': str(root / 'data')}], priority_batches=[{'name': 'home', 'paths': [path]}], bulk_leaves_free=0.1)
            phase = M.priority_config(base, base['priority_batches'][0]); sources = M.plan(phase); spec = M.spec_hash(phase, sources)
            start = {'at': 100000, 'spec': spec, 'sources': [sources[0]['name']],
                     'source_paths': {sources[0]['name']: {'path': path, 'masks': []}}}
            run = {'epoch': 100002, 'status': 'Success', 'failed': 0, 'considered': 1000, 'backed_up': 300, 'present': 700}
            (state / 'cycle.json').write_text(json.dumps({'phase': 'home', 'phase_config': phase, 'receipts': {}, 'gave_up': {'home': 100001}}))
            for now, count, more in steps:
                seen = dict({'running': False, 'last_start': start, 'last': run, 'last_success': run, 'spec': spec, 'actions': [],
                             'storage': {'used_gb': 9900.0, 'total_gb': 10000.0}, 'problems': []}, **more)
                with mock.patch.object(M, 'STATE', state), mock.patch.object(M.time, 'time', return_value=now), \
                        mock.patch.object(M, 'tick', return_value=seen), mock.patch.object(M, 'count_source_files', return_value=count), \
                        mock.patch.object(M, 'compare_with_index', return_value=None):
                    M.cycle(base)
            return json.loads((state / 'cycle.json').read_text())

    def test_a_failed_run_never_uses_the_success_of_the_run_before_it(self):
        failed = {'epoch': 100001, 'status': 'Failure', 'failed': 1000, 'considered': 1000, 'backed_up': 0, 'present': 0}
        before = {'epoch': 99950, 'status': 'Success', 'failed': 0, 'considered': 1000, 'backed_up': 1000, 'present': 0}
        ledger = self.ticks([(100600, 1000, {'last': failed, 'last_success': before})], whole=False)
        self.assertEqual(ledger['receipts'], {})

    def test_a_receipt_is_never_given_on_an_old_count(self):
        """The count was right but a passing fault held the receipt back; by the next tick a file had arrived."""
        ledger = self.ticks([(100600, 1000, {'problems': ['tc inspect failed']}), (100900, 1001, {})], whole=False)
        self.assertEqual(ledger['receipts'], {})
        ledger = self.ticks([(100600, 1000, {'problems': ['tc inspect failed']}), (100900, 1000, {})], whole=False)
        self.assertIn('home', ledger['receipts'])

    def test_a_short_run_does_not_become_a_pass_by_waiting(self):
        self.assertNotIn('passes', self.ticks([(100600, 1003, {}), (100000 + 9 * 3600, 1003, {})]))


class BandwidthShaping(unittest.TestCase):
    def test_desired_bandwidth_mbit_day_night_and_unset(self):
        import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Australia/Perth")
        self.assertIsNone(M.desired_bandwidth_mbit(cfg()))
        c = cfg(bandwidth={"day_mbit": 14, "night_mbit": 24, "day_start_h": 7, "night_start_h": 23, "tz": "Australia/Perth"})
        self.assertEqual(M.desired_bandwidth_mbit(c, datetime.datetime(2026, 11, 30, 10, 0, tzinfo=tz).timestamp()), 14)
        self.assertEqual(M.desired_bandwidth_mbit(c, datetime.datetime(2026, 11, 30, 23, 30, tzinfo=tz).timestamp()), 24)
        self.assertEqual(M.desired_bandwidth_mbit(c, datetime.datetime(2026, 11, 30, 2, 0, tzinfo=tz).timestamp()), 24)
        self.assertEqual(M.desired_bandwidth_mbit(c, datetime.datetime(2026, 11, 30, 7, 0, tzinfo=tz).timestamp()), 14)

    def test_ensure_shaping_noop_dry_and_apply(self):
        import datetime
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Australia/Perth")
        day_ts = datetime.datetime(2026, 11, 30, 11, 0, tzinfo=tz).timestamp()
        c = cfg(bandwidth={"day_mbit": 14, "night_mbit": 24})
        actions, problems = [], []
        with patch.object(M, "run", return_value=(0, "qdisc cake 8001: root refcnt 2 bandwidth 14Mbit besteffort nat\n", "")) as mock_run:
            self.assertEqual(M.ensure_shaping(c, False, actions, problems, now=day_ts), 14)
        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual((actions, problems), ([], []))

        actions, problems = [], []
        with patch.object(M, "run", return_value=(0, "qdisc pfifo_fast 0: root refcnt 2\n", "")) as mock_run:
            self.assertEqual(M.ensure_shaping(c, True, actions, problems, now=day_ts), 14)
        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(actions, ["would shape the VM to 14mbit"])

        actions, problems = [], []
        with patch.object(M, "run", side_effect=[
            (0, "qdisc pfifo_fast 0: root refcnt 2\n", ""),
            (0, "", ""),
        ]) as mock_run:
            self.assertEqual(M.ensure_shaping(c, False, actions, problems, now=day_ts), 14)
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(actions, ["shaped the VM to 14mbit"])
        self.assertEqual(problems, [])

    def test_the_limit_goes_on_the_interface_with_the_route_out(self):
        """31 Dec 2026: with a second network the VM's way out is no longer eth0. The scripts run against stand-ins."""
        import importlib.machinery, importlib.util, os, subprocess, tempfile
        l = importlib.machinery.SourceFileLoader("bwg", str(ROOT / "bin/bw-governor"))
        g = importlib.util.module_from_spec(importlib.util.spec_from_loader("bwg", l)); l.exec_module(g)
        self.assertEqual(g.EGRESS, M.EGRESS)
        for target in (4, 14, 30, 60):
            for level in (0.25, 0.34, 0.7, 1.0):
                self.assertEqual(g.governed_mbit(target, level), M.governed_mbit(target, level))
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (("ip", 'cat "$HERE/route"'), ("sudo", 'exec "$@"'),
                               ("tc", 'echo "$*" >> "$HERE/asked"; echo "qdisc fq_codel 0: root"'),
                               ("limactl", 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"')):
                Path(tmp, name).write_text(f'#!/bin/sh\n{body}\n'); Path(tmp, name).chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", HERE=tmp)
            def run(c, cmd, timeout=0):
                p = subprocess.run(cmd, capture_output=True, text=True, env=env); return p.returncode, p.stdout, p.stderr
            for route, dev in (("1.1.1.1 via 192.0.2.1 dev lima0 src 192.0.2.3 uid 0 \\    cache", "lima0"),
                               ("1.1.1.1 via 198.51.100.2 dev eth0 src 198.51.100.15 uid 0", "eth0")):
                Path(tmp, "route").write_text(route + "\n"); Path(tmp, "asked").write_text("")
                actions, problems = [], []
                with mock.patch.object(M, "run", run):
                    self.assertEqual(M.ensure_shaping(cfg(bandwidth={"day_mbit": 14, "night_mbit": 14}), False, actions, problems), 14)
                self.assertEqual(problems, [])
                self.assertEqual(Path(tmp, "asked").read_text().splitlines(),
                                 [f"qdisc show dev {dev}", f"qdisc replace dev {dev} root cake bandwidth 14mbit besteffort nat"])
            Path(tmp, "route").write_text(""); problems = []
            with mock.patch.object(M, "run", run):
                self.assertIsNone(M.ensure_shaping(cfg(bandwidth={"day_mbit": 14, "night_mbit": 14}), False, [], problems))
            self.assertIn("no route out", problems[0])

    def test_a_tick_keeps_the_level_the_governor_found(self):
        import tempfile
        c = cfg(bandwidth={"day_mbit": 30, "night_mbit": 30}); now = 1798700000
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp, "state.json")
            with mock.patch.object(M, "GOVERNOR", state), mock.patch.object(M, "run", return_value=(0, "qdisc fq_codel 0: root", "")):
                shaped = lambda: M.ensure_shaping(c, True, [], [], now=now)
                self.assertEqual(shaped(), 30)                                    # no governor
                state.write_text('{"level": 0.5, "checked_at": %d}' % (now - 300)); self.assertEqual(shaped(), 15)
                state.write_text('{"level": 0.5, "checked_at": %d}' % (now - 3600)); self.assertEqual(shaped(), 30)   # it stopped
                state.write_text('{"backed_off": true}'); self.assertEqual(shaped(), 30)
                state.write_text('['); self.assertEqual(shaped(), 30)

    def test_cycle_applies_live_bandwidth_to_saved_phase_config(self):
        import tempfile, json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / "data/laptop").mkdir(parents=True); state = root / "state"; state.mkdir()
            base = cfg(sources=[{"name": "A", "path": str(root / "data")}],
                       priority_batches=[{"name": "laptop", "paths": [str(root / "data/laptop")]}],
                       bandwidth={"day_mbit": 14, "night_mbit": 24})
            stale_phase = cfg(sources=[{"name": "A", "path": str(root / "data")}],
                              priority_batches=[{"name": "laptop", "paths": [str(root / "data/laptop")]}])
            (state / "cycle.json").write_text(json.dumps({"phase": "laptop", "phase_config": stale_phase, "receipts": {}}))
            seen = []
            def fake_tick(c, dry=False):
                seen.append(c.get("bandwidth"))
                return {"running": True, "last_start": {}, "last_success": {}, "spec": "x", "problems": []}
            with patch.object(M, "STATE", state), patch.object(M, "tick", side_effect=fake_tick):
                M.cycle(base, dry=True)
            self.assertEqual(seen, [{"day_mbit": 14, "night_mbit": 24}])


class CoverageCredit(unittest.TestCase):
    """A success with failed==0 must not credit a source when the audit gap is wide or the
    client considered far fewer files than the previous successful run of that source."""

    def test_gap_limit_is_the_larger_of_1000_and_one_percent(self):
        self.assertFalse(M.wide_gap(101000, 100000))       # exactly 1000, the floor
        self.assertTrue(M.wide_gap(101001, 100000))
        self.assertFalse(M.wide_gap(202000, 200000))       # exactly 1%
        self.assertTrue(M.wide_gap(202001, 200000))
        self.assertFalse(M.wide_gap(1100, 100))            # under the 1000 floor
        self.assertTrue(M.wide_gap(1101, 100))
        self.assertFalse(M.wide_gap(5000, 5000))
        self.assertFalse(M.wide_gap(0, 5))
        self.assertFalse(M.wide_gap(100, None))

    def test_a_folder_that_shrinks_by_design_is_credited_when_every_file_on_disk_was_considered(self):
        # 31 Dec 2026: macOS had cleared all but 85 of 532 Photos originals from a laptop; the run held all 85.
        start = {'at': 100, 'sources': ['H/o'], 'source_paths': {'H/o': {'path': '/h/lib/originals', 'masks': []}}}
        good = {'epoch': 110, 'status': 'Success', 'failed': 0, 'considered': 85}
        def look(on_disk, shrink, considered=85):
            audit = {'counted_for': 110, 'files_on_disk': on_disk}
            return M.coverage_problems(audit, dict(good, considered=considered), start, {'H/o': 532}, shrink)
        self.assertEqual(look(85, ['/h/lib/originals/']), ([], []))
        self.assertEqual(look(85, [])[1], ['H/o'])
        self.assertEqual(look(85, ['/h/lib'])[1], ['H/o'])          # named exactly, or the rule stands
        self.assertEqual(look(90, ['/h/lib/originals'])[1], ['H/o'])
        self.assertEqual(look(None, ['/h/lib/originals'])[1], ['H/o'])
        self.assertEqual(look(0, ['/h/lib/originals'], 0)[1], ['H/o'])

    def test_a_run_under_way_is_not_judged_by_the_success_before_it(self):
        # 31 Dec 2026: 85 originals finished, the whole library started, and the library "fell from 330636 to 85".
        done = {'epoch': 1000, 'status': 'Success', 'failed': 0, 'considered': 85}
        audit = {'counted_for': 1000, 'files_on_disk': 5000}
        def look(at):
            return M.coverage_problems(audit, done, {'at': at, 'sources': ['H/lib']}, {'H/lib': 330636})
        self.assertEqual(look(2200), ([], []))
        self.assertEqual(M.holds({'H/lib': 7}, done, {'at': 2200, 'sources': ['H/lib']}), {'H/lib': 7})
        problems, blocked = look(990)                      # its own run is still judged, gap and fall
        self.assertEqual((len(problems), blocked), (2, ['H/lib']))

    def test_considered_fell_is_more_than_thirty_percent(self):
        self.assertFalse(M.considered_fell(1000, 700))
        self.assertTrue(M.considered_fell(1000, 699))
        self.assertFalse(M.considered_fell(1000, 1000))
        self.assertFalse(M.considered_fell(None, 10))
        self.assertFalse(M.considered_fell(1000, None))

    def test_baseline_comes_from_the_audit_or_the_last_credited_success(self):
        previous = {"held": {"A": 1004, "B": 50}, "last_success": {"epoch": 1004, "considered": 80},
                    "coverage": {}}
        self.assertEqual(M.source_baseline(previous), {"A": 80})
        previous["coverage"] = {"source_considered": {"A": 80, "B": 10}}
        self.assertEqual(M.source_baseline(previous), {"A": 80, "B": 10})

    def test_a_wide_gap_or_a_collapse_blocks_credit(self):
        success = {"epoch": 1004, "failed": 0, "considered": 100000}
        start = {"at": 1000, "sources": ["A", "B"]}
        problems, blocked = M.coverage_problems(
            {"files_on_disk": 101001, "counted_for": 1004}, success, start, {"A": 100000, "B": 100000})
        self.assertTrue(any("coverage gap" in p for p in problems))
        self.assertEqual(M.holds({"A": 5}, success, start, skip=blocked), {"A": 5})
        problems, blocked = M.coverage_problems(
            {"files_on_disk": 5000, "counted_for": 1004},
            {"epoch": 1004, "failed": 0, "considered": 5000}, start, {"A": 10000})
        self.assertTrue(any("A:" in p and "fell" in p for p in problems))
        self.assertNotIn("B", blocked)
        self.assertIn("A", blocked)
        self.assertEqual(M.holds({}, {"epoch": 1004, "failed": 0, "considered": 5000}, start, skip=blocked),
                         {"B": 1004})


class MountSyntax(unittest.TestCase):
    def test_a_comma_in_the_source_path_is_a_problem_and_is_not_mounted(self):
        problems = []
        args, spec = M.container_args(cfg(), [{"name": "A", "path": "/V/A,B", "masks": []}], problems)
        self.assertTrue(any("comma" in p for p in problems))
        self.assertFalse(any(isinstance(a, str) and a.startswith("type=bind") for a in args))
        self.assertEqual(spec, M.spec_hash(cfg(), []))

    def test_tmpfs_masks_stay_tmpfs(self):
        args, _spec = M.container_args(cfg(), [{"name": "A", "path": "/V/A", "masks": ["cache"]}])
        self.assertIn("type=tmpfs,destination=/backup/A/cache,tmpfs-size=1m", args)
        self.assertIn("type=bind,src=/V/A,dst=/backup/A,readonly", args)


class VmRemount(unittest.TestCase):
    def test_a_failed_remount_is_a_problem(self):
        from unittest.mock import patch
        actions, problems = [], []
        calls = {"n": 0}

        def fake_status(_cfg):
            calls["n"] += 1
            return ("Stopped", ["/old"]) if calls["n"] == 1 else ("Running", ["/old"])

        def fake_run(_cfg, args, timeout=120, stdin=None):
            if args[:2] == ["limactl", "edit"]:
                return 1, "", "edit refused"
            return 0, "", ""

        with patch.object(M, "run", side_effect=fake_run), patch.object(M, "vm_status", side_effect=fake_status):
            ok = M.ensure_vm(cfg(), False, actions, problems, idle=True)
        self.assertTrue(ok)
        self.assertTrue(any(p.startswith("VM remount failed") for p in problems))
        self.assertTrue(any(a.startswith("VM remount failed") for a in actions))

    def test_a_successful_remount_is_only_an_action(self):
        from unittest.mock import patch
        actions, problems = [], []

        def fake_status(_cfg):
            fake_status.n += 1
            return ("Stopped", ["/old"]) if fake_status.n == 1 else ("Running", ["/Volumes", str(Path.home())])
        fake_status.n = 0

        with patch.object(M, "run", return_value=(0, "", "")), patch.object(M, "vm_status", side_effect=fake_status):
            ok = M.ensure_vm(cfg(), False, actions, problems, idle=True)
        self.assertTrue(ok)
        self.assertEqual(problems, [])
        self.assertIn("remounted VM", actions)


class TickSecurity(unittest.TestCase):
    """tick must surface these as problems: the exit code is 1 iff problems is non-empty,
    and holds() must not credit a source the audit cannot stand behind."""

    NOW = 1_800_000_000

    def run_tick(self, base, previous, sources, *, container=None, runs=None, exec_=None, run=None,
                 ensure_vm=True):
        import json, tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "status.json").write_text(json.dumps(previous))
            spec = M.spec_hash(base, [s for s in sources if not s.get("missing") and not s.get("waiting")])
            with patch.object(M, "STATE", state), \
                    patch.object(M, "ensure_vm", return_value=ensure_vm), \
                    patch.object(M, "plan", return_value=sources), \
                    patch.object(M, "storage", return_value=None), \
                    patch.object(M.time, "time", return_value=self.NOW), \
                    patch.object(M, "backup_age", return_value=None), \
                    patch.object(M, "runs", return_value=runs if runs is not None else []), \
                    patch.object(M, "exec_", side_effect=exec_ or (lambda *a, **k: (0, "0\n", ""))), \
                    patch.object(M, "container", side_effect=container) if callable(container) else \
                    patch.object(M, "container", return_value=container or (True, spec)), \
                    patch.object(M, "run", side_effect=run or (lambda *a, **k: (0, "", ""))):
                return M.tick(base)

    def test_no_answer_about_space_keeps_the_last_known_figure(self):
        known = {"used_gb": 8979.47, "total_gb": 10000.0}
        status = self.run_tick(cfg(), {"login_backup_at": self.NOW, "storage": known}, [])   # storage() gives None here
        self.assertEqual(status["storage"], known)

    def test_a_missing_source_is_named_and_left_out(self):
        sources = [{"name": "Gone", "path": "/no/such", "masks": [], "waiting": None, "missing": True},
                   {"name": "Later", "path": "/later", "masks": [], "waiting": "after stamp", "missing": False}]
        status = self.run_tick(cfg(), {"login_backup_at": self.NOW}, sources, ensure_vm=False,
                               container=(False, None))
        self.assertTrue(any("Gone" in p and "unopenable" in p for p in status["problems"]))
        self.assertFalse(any("Later" in p for p in status["problems"]))
        self.assertNotIn("Gone", status.get("mounted") or [])

    def test_a_login_copy_that_fails_is_not_recorded_as_made(self):
        """30 Dec 2026: a night's copy came out empty, and status.json gave its hour as the last copy."""
        import subprocess, tempfile
        sources = [{"name": "A", "path": "/data/a", "masks": [], "waiting": None, "missing": False}]
        tried = mock.Mock(return_value="No space left")
        with mock.patch.object(M, "save_login", tried):
            status = self.run_tick(cfg(), {"login_backup_at": self.NOW}, sources)     # no file: the old record is not believed
            self.assertEqual((status["login_backup_at"], status["login_backup_failed"]), (None, "No space left"))
            self.run_tick(cfg(), {"login_backup_tried": self.NOW - 3600}, sources)
            self.assertEqual(tried.call_count, 1)                                     # not at every tick: it can take minutes
            tried.return_value = ""
            status = self.run_tick(cfg(), {"login_backup_tried": self.NOW - 4 * 3600, "login_backup_failed": "No space left"}, sources)
            self.assertEqual((status["login_backup_at"], status["login_backup_failed"]), (self.NOW, ""))
        import gzip, io, tarfile
        buf = io.BytesIO()
        data = b"synthetic backup history\n" * 50000
        with tarfile.open(fileobj=buf, mode="w") as f:
            item = tarfile.TarInfo("history.txt")
            item.size = len(data)
            f.addfile(item, io.BytesIO(data))
        archive = buf.getvalue()

        def result(rc, out, err):
            def write(*args, stdout, **kwargs):
                stdout.write(out)
                return subprocess.CompletedProcess(args, rc, None, err)
            return write

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(M, "STATE", Path(tmp)), mock.patch.object(M, "env_for", return_value={}):
            path = Path(tmp) / "login-backup.tar"
            path.write_bytes(archive)
            with mock.patch.object(M.subprocess, "run", side_effect=result(0, b"", b"")):
                self.assertTrue(M.save_login({}))
            self.assertEqual(path.read_bytes(), archive)
            with mock.patch.object(M.subprocess, "run", side_effect=result(0, archive, b"")):
                self.assertEqual(M.save_login({}), "")
            good = path.read_bytes()
            self.assertLess(len(good), len(archive))
            self.assertEqual(gzip.decompress(good), archive)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(subprocess.check_output(["tar", "-xOf", path, "history.txt"]), data)
            # A copy that breaks off is made again at once; one that docker itself failed is not.
            cut = archive[:512 + len(data)]
            for given, tries, says in [([(0, cut), (0, archive)], 2, ""), ([(0, cut)] * 3, 3, "history.txt (3 tries)"),
                                       ([(1, archive)], 1, "failed")]:
                fakes = [result(rc, out, b"failed") for rc, out in given]
                with mock.patch.object(M.subprocess, "run", side_effect=lambda *a, **k: fakes.pop(0)(*a, **k)) as docker:
                    why = M.save_login({})
                self.assertEqual((docker.call_count, why[-len(says):] if says else why), (tries, says))
                if not says:        # made anew: the same content, under the second it was made in
                    self.assertEqual(gzip.decompress(path.read_bytes()), archive)
                    good = path.read_bytes()
                self.assertEqual(path.read_bytes(), good)       # a failed one leaves the last good copy as it was
                self.assertEqual([p.name for p in Path(tmp).iterdir()], ["login-backup.tar"])
            for rc, out in [(1, archive), (0, b""), (0, b"invalid"), (0, bytes(10240)),
                            (0, archive[:8192]), (0, archive[:512 + len(data)])]:
                with mock.patch.object(M.subprocess, "run", side_effect=result(rc, out, b"failed")):
                    self.assertTrue(M.save_login({}))
            with mock.patch.object(M.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 600)):
                self.assertIn("10 minutes", M.save_login({}))
            with mock.patch.object(M.os, "fsync", side_effect=OSError("disk full")), \
                 mock.patch.object(M.subprocess, "run", side_effect=result(0, archive, b"")):
                self.assertIn("disk full", M.save_login({}))
            self.assertEqual([(p.name, p.read_bytes()) for p in Path(tmp).iterdir()], [("login-backup.tar", good)])
            path.write_bytes(good[:-8] + bytes(8))
            with self.assertRaisesRegex(M.BrokenArchive, "CRC"):
                M.check_login_archive(path)

    def test_partial_count_cannot_credit_success(self):
        sources = [{"name": "A", "path": "/data/a", "masks": [], "waiting": None, "missing": False}]
        spec = M.spec_hash(cfg(), sources)
        success = {"epoch": self.NOW - 40, "status": "Success", "failed": 0, "considered": 100000}
        previous = {"login_backup_at": self.NOW, "held": {"A": 100},
                    "last_start": {"at": self.NOW - 50, "spec": spec, "sources": ["A"]},
                    "coverage": {"source_considered": {"A": 100000}}}
        def exec_(_cfg, script, timeout=60):
            if "find /backup" in script:
                return 1, "100000\n", "read error"
            return 0, "", ""
        status = self.run_tick(cfg(), previous, sources, runs=[success], exec_=exec_,
                               container=(True, spec))
        self.assertTrue(any("source file count failed" in p for p in status["problems"]))
        self.assertEqual(status["held"].get("A"), 100)

    def test_a_wide_gap_is_a_problem_and_is_not_held(self):
        sources = [{"name": "A", "path": "/data/a", "masks": [], "waiting": None, "missing": False}]
        spec = M.spec_hash(cfg(), sources)
        success = {"epoch": self.NOW - 40, "status": "Success", "failed": 0, "considered": 100000}
        previous = {"login_backup_at": self.NOW, "held": {"A": 100},
                    "last_start": {"at": self.NOW - 50, "spec": spec, "sources": ["A"]},
                    "coverage": {"source_considered": {"A": 100000}}}
        def exec_(_cfg, script, timeout=60):
            if "find /backup" in script:
                return 0, "200000\n", ""
            return 0, "", ""
        status = self.run_tick(cfg(), previous, sources, runs=[success], exec_=exec_,
                               container=(True, spec))
        self.assertTrue(any("coverage gap" in p for p in status["problems"]))
        self.assertEqual(status["held"].get("A"), 100)

    def test_a_collapse_in_considered_is_a_problem_and_is_not_held(self):
        sources = [{"name": "A", "path": "/data/a", "masks": [], "waiting": None, "missing": False}]
        spec = M.spec_hash(cfg(), sources)
        success = {"epoch": self.NOW - 40, "status": "Success", "failed": 0, "considered": 5000}
        previous = {"login_backup_at": self.NOW, "held": {"A": 100},
                    "last_start": {"at": self.NOW - 50, "spec": spec, "sources": ["A"]},
                    "last_success": {"epoch": 100, "considered": 10000, "failed": 0},
                    "coverage": {"counted_for": 100, "files_on_disk": 10000, "considered": 10000}}
        def exec_(_cfg, script, timeout=60):
            if "find /backup" in script:
                return 0, "5000\n", ""
            return 0, "", ""
        status = self.run_tick(cfg(), previous, sources, runs=[success], exec_=exec_,
                               container=(True, spec))
        self.assertTrue(any("A:" in p and "fell" in p for p in status["problems"]))
        self.assertEqual(status["held"].get("A"), 100)

    def test_a_carried_mask_is_retried_and_kept_only_while_it_fails(self):
        src = {"name": "home", "path": "/home/u", "masks": [".Trash"], "waiting": None, "missing": False}
        base = cfg()
        old_spec = M.spec_hash(base, [dict(src, masks=[])])
        previous = {"unmountable_masks": ["home/.Trash"], "login_backup_at": self.NOW, "running": False}
        calls = []

        def fake_run(_cfg, args, timeout=120, stdin=None):
            calls.append(list(args))
            if len(args) > 1 and args[1] == "run" and any("tmpfs" in str(a) and ".Trash" in str(a) for a in args):
                return 1, "", UnmountableMask.ERR
            return 0, "", ""

        seen = {"n": 0}

        def fake_container(_cfg):
            seen["n"] += 1
            return (False, old_spec) if seen["n"] == 1 else (True, old_spec)

        status = self.run_tick(base, previous, [src], container=fake_container, run=fake_run, runs=[])
        mounted = [a for a in calls if len(a) > 1 and a[1] == "run"]
        self.assertTrue(mounted, "the carried mask was not tried again")
        self.assertTrue(any(".Trash" in str(a) for a in mounted[0]))
        self.assertFalse(any(a[:3] == ["limactl", "stop", "-f"] for a in calls))
        self.assertEqual(status["unmountable_masks"], ["home/.Trash"])

        calls.clear()
        seen["n"] = 0
        fresh = {"name": "home", "path": "/home/u", "masks": [".Trash"], "waiting": None, "missing": False}
        status = self.run_tick(base, previous, [fresh], container=fake_container,
                               run=lambda *a, **k: calls.append(list(a[1])) or (0, "", ""), runs=[])
        self.assertEqual(status["unmountable_masks"], [])
        self.assertTrue(any(".Trash" in str(a) for a in calls if "run" in a[:2]))


class LiveErrors(unittest.TestCase):
    def test_status_counters_include_failures_missing_from_the_run_log(self):
        with mock.patch.object(M, "exec_", return_value=(0, "101 20\n102 0\n103 7\n101 30\n", "")):
            self.assertEqual(M.worker_errors({}, 100), 57)

    def test_missing_stale_and_unreadable_are_not_zero(self):
        for result in ((0, "", ""), (0, "99 999\n", ""), (0, "101 invalid", ""), (1, "101 0", "")):
            with mock.patch.object(M, "exec_", return_value=result):
                self.assertIsNone(M.worker_errors({}, 100))
        with mock.patch.object(M, "exec_", return_value=(0, "99 33\n101 0\n", "")):
            self.assertEqual(M.worker_errors({}, 100), 0)
            self.assertIsNone(M.worker_errors({}, None))

    def test_change_in_errors_is_not_byte_progress(self):
        ledger = {}
        s = {'running': True, 'last_start': {'at': 100}, 'progress': {'sent_bytes': 10, 'file_errors': 3}}
        M.seconds_without_progress(ledger, s, 200)
        s['progress']['file_errors'] = 8
        self.assertEqual(M.seconds_without_progress(ledger, s, 240), 40)


if __name__ == "__main__":
    unittest.main()
