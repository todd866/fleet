#!/opt/homebrew/opt/python@3.15/bin/python3.15
"""idrive-ingest: which sources mount, what is blanked, when a backup starts, how runs are read.

Each test names a production break: a second copy uploaded (a mask lost), a source read while a
migration still holds its disk, a run started twice a day or never after a source is added, or a
failed run read as a success.
"""
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load():
    loader = importlib.machinery.SourceFileLoader("idrive_ingest", str(ROOT / "bin/idrive-ingest"))
    spec = importlib.util.spec_from_loader("idrive_ingest", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


M = load()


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
        self.assertIn("/V/Media Mirror:/backup/Media Mirror:ro", args)
        self.assertIn("type=tmpfs,destination=/backup/Media Mirror/Old.sparsebundle,tmpfs-size=1m", args)
        self.assertIn(f"fleet.idrive-ingest.spec={spec}", args)
        self.assertEqual(args[-1], "img:1")

    def test_the_spec_changes_with_the_sources(self):
        one = [{"name": "A", "path": "/a", "masks": []}]
        two = one + [{"name": "B", "path": "/b", "masks": []}]
        self.assertNotEqual(M.spec_hash(cfg(), one), M.spec_hash(cfg(), two))
        self.assertEqual(M.spec_hash(cfg(), one), M.spec_hash(cfg(), list(one)))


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
        self.assertEqual(row["failures"][0]["reason"], "file name too long.")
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


if __name__ == "__main__":
    unittest.main()

class PriorityCycle(unittest.TestCase):
    def test_scoped_mount_keeps_existing_cloud_path_and_masks(self):
        base=cfg(sources=[{'name':'Archive','path':'/Volumes/Archive','mask':[{'path':'laptop/cache','why':'cache'}]}])
        scoped=M.priority_config(base,{'paths':['/Volumes/Archive/laptop']})
        source=M.plan(scoped,isdir=lambda p:True)[0]
        self.assertEqual(source['name'],'Archive/laptop')
        self.assertEqual(source['path'],'/Volumes/Archive/laptop')
        self.assertEqual(source['masks'],['cache'])
        args,_=M.container_args(scoped,[source])
        self.assertIn('/Volumes/Archive/laptop:/backup/Archive/laptop:ro',args)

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
            (state/'cycle.json').write_text(json.dumps({'phase':'laptop','phase_config':phase,'receipts':{}}))
            with patch.object(M,'STATE',state),patch.object(M.time,'time',return_value=100000),patch.object(M,'tick',side_effect=[observed,{'running':True}]) as tick,patch.object(M,'exec_',return_value=(0,'1','')):
                result=M.cycle(base)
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
            with patch.object(M,'STATE',state),patch.object(M.time,'time',return_value=100000),patch.object(M,'tick',side_effect=[observed,{'running':True}]) as tick,patch.object(M,'exec_',return_value=(0,'2','')):
                result=M.cycle(base)
            self.assertEqual(result['cycle']['phase'],'laptop')
            self.assertIsNone(result['last_full_success_epoch'])
            self.assertEqual(result['scope_receipts'],[])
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
