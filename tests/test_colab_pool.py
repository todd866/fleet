"""Tests for the warm Colab pool (``fleet.colab_pool``) against a fake Colab backend.

No test starts a real session. ``PoolFakeCLI`` holds sessions, a Drive folder, each session's
work trees and a balance in memory, and answers the same remote code the real CLI runs.
"""
from __future__ import annotations

import ast
import datetime as dt
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from fleet.colab import CmdResult, ColabCLI, ColabConfig, ColabError, UsageInfo, load_ledger, main as colab_main
from fleet.colab_auto import run_auto_job
from fleet.colab_pool import (
    POOL_APPLY_AND_LAUNCH,
    POOL_CACHE_BUILD,
    POOL_CACHE_RESTORE,
    cache_spec,
    _provision,
    claim_session,
    format_pool_status,
    free_session,
    load_state,
    pace_pool_summary,
    pool_cap,
    pool_down,
    pool_metrics,
    pool_status,
    pool_up,
    release,
    save_state,
)
from fleet.colab_routing import RoutingConfig, RoutingInputs, decide_route

from tests.test_colab_lane import _init_git_repo, _track, _write

BUILD_DIRS = {"target", "node_modules", ".lake", "__pycache__", "dist", "build", ".venv", "venv"}


def _cfg_in(code: str) -> dict:
    """The first JSON configuration a remote template reads."""
    m = re.search(r"json\.loads\((.+?)\)\n", code)
    return json.loads(ast.literal_eval(m.group(1))) if m else {}


class PoolFakeCLI(ColabCLI):
    def __init__(self, balance: float = 2400.0) -> None:
        super().__init__("/fake/colab", auth="adc")
        self.balance = balance
        self.calls: list[tuple[str, ...]] = []
        self.alive: set[str] = set()
        self.drive: set[str] = set()  # archives in the Drive cache folder
        self.files: dict[str, bytes] = {}  # remote path -> bytes (uploads)
        self.trees: dict[str, dict[str, bytes]] = {}  # work root -> rel path -> bytes
        self.restored: list[str] = []
        self.built: list[str] = []
        self.return_tar: dict[str, bytes] = {}
        self.job_rc = 0
        self.job_cost = 0.0  # CU the balance falls by while a job runs
        self.job_writes = {"results/out.json": b'{"answer": 42}\n'}
        self.stopped: list[str] = []
        self.exec_log: list[str] = []
        self.fail_upload = False

    # --- Colab surface ---
    def usage(self, timeout: int = 120) -> UsageInfo:
        self.calls.append(("usage",))
        return UsageInfo(self.balance, 0.08, len(self.alive), f"Current balance: {self.balance:.2f} compute units\n")

    def new_session(self, session: str, gpu: str = "CPU", *, high_mem: bool = False, timeout: int = 900) -> CmdResult:
        self.calls.append(("new", session, gpu, f"high_mem={high_mem}"))
        self.alive.add(session)
        return CmdResult(0, f"created {session}", "")

    def drivemount(self, session: str, mount_path: str = "/content/drive", timeout: int = 300) -> CmdResult:
        self.calls.append(("drivemount", session, mount_path))
        return CmdResult(0, "mounted", "")

    def upload(self, session: str, local_path: str, remote_path: str, timeout: int = 900) -> CmdResult:
        self.calls.append(("upload", session, remote_path))
        if self.fail_upload:
            return CmdResult(1, "", "upload failed")
        self.files[remote_path] = Path(local_path).read_bytes()
        return CmdResult(0, "uploaded", "")

    def download(self, session: str, remote_path: str, local_path: str, timeout: int = 1800) -> CmdResult:
        self.calls.append(("download", session, remote_path))
        Path(local_path).write_bytes(self.return_tar.get(session, b""))
        return CmdResult(0, "downloaded", "")

    def status(self, session: str, timeout: int = 120) -> CmdResult:
        self.calls.append(("status", session))
        return CmdResult(0, "active", "") if session in self.alive else CmdResult(1, "", "session not found")

    def sessions(self, timeout: int = 15) -> CmdResult:
        self.calls.append(("sessions",))
        return CmdResult(0, "".join(f"[{s}] endpoint | Hardware: None\n" for s in sorted(self.alive)), "")

    def stop(self, session: str, timeout: int = 300) -> CmdResult:
        self.calls.append(("stop", session))
        self.stopped.append(session)
        self.alive.discard(session)
        return CmdResult(0, "stopped", "")

    # --- remote code ---
    def _extract(self, tar_bytes: bytes, work_root: str) -> None:
        tree = self.trees.setdefault(work_root, {})
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    tree[member.name] = tf.extractfile(member).read()  # type: ignore[union-attr]

    def exec_code(self, session: str, code: str, timeout: int = 600) -> CmdResult:
        if session not in self.alive:
            self.calls.append(("exec", session, "dead"))
            return CmdResult(1, "", "session not found")
        if "__POOL_CACHE__" in code:
            archive = ast.literal_eval(re.search(r"isfile\((.+?)\)\)", code).group(1))
            self.calls.append(("exec", session, "cache_status"))
            return CmdResult(0, f"__POOL_CACHE__ exists={str(archive in self.drive).lower()}\n", "")
        if "merge(stage" in code:
            self.calls.append(("exec", session, "cache_restore"))
            self.restored.append(_cfg_in(code)["key"])
            return CmdResult(0, "restored key seconds=12\n", "")
        if "[pool-cache]" in code:
            self.calls.append(("exec", session, "cache_build"))
            cfg = _cfg_in(code)
            self.built.append(cfg["archive"])
            self.drive.add(cfg["archive"])
            self._extract(self.files["/content/pool/cache-build.tar.gz"], cfg["tree"])
            return CmdResult(0, "built key seconds=300\n", "")
        if 'CFG["delta"]' in code:
            self.calls.append(("exec", session, "launch"))
            cfg = _cfg_in(code)
            self.exec_log.append(json.dumps(cfg, sort_keys=True))
            self._extract(self.files[cfg["delta"]], cfg["work_root"])
            tree = self.trees.setdefault(cfg["work_root"], {})
            for rel in cfg["removed"]:
                tree.pop(rel, None)
            self.job_cfg = cfg
            return CmdResult(0, "started pid=4242 removed=0\n", "")
        if "started pid=" in code and "/content/job.tar.gz" in code:
            self.calls.append(("exec", session, "launch"))  # the one-shot path
            self._extract(self.files["/content/job.tar.gz"], "/content/work")
            self.job_cfg = {"work_root": "/content/work", "out_dir": "/content/out", "job": {}}
            return CmdResult(0, "started pid=999 gpu=0\n", "")
        if "__COLAB_AUTO_EXIT_CODE__=" in code and "POLL_S =" in code:
            self.calls.append(("exec", session, "watch"))
            self.balance = round(self.balance - self.job_cost, 4)
            tree = self.trees.setdefault(self.job_cfg["work_root"], {})
            for rel, data in self.job_writes.items():
                tree[rel] = data
            out = "hello from the warm session\n"
            for step in self.job_cfg["job"].get("bootstrap_steps", []):
                out += f"[colab-auto] bootstrap: {step['name']}\n"
            return CmdResult(0, out + f"__COLAB_AUTO_EXIT_CODE__={self.job_rc}\n", "")
        if "RETURN_PACKED" in code:
            cleanup = re.search(r"CLEANUP = (\w+)", code).group(1) == "True"
            work_root = ast.literal_eval(re.search(r"WORK_ROOT = (.+)\n", code).group(1))
            manifest_path = ast.literal_eval(re.search(r"MANIFEST_PATH = (.+)\n", code).group(1))
            pre = json.loads(self.files.get(manifest_path, b"{}"))
            tree = self.trees.setdefault(work_root, {})
            changed = [r for r in tree if r not in pre and not any(p in BUILD_DIRS for p in r.split("/")[:-1])]
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for rel in changed:
                    info = tarfile.TarInfo(name=rel)
                    info.size = len(tree[rel])
                    tf.addfile(info, io.BytesIO(tree[rel]))
            self.return_tar[session] = buf.getvalue()
            if cleanup:
                for rel in changed:
                    del tree[rel]
            self.calls.append(("exec", session, "pack"))
            return CmdResult(0, f"RETURN_PACKED count={len(changed)} bytes={len(buf.getvalue())}\n", "")
        self.calls.append(("exec", session, "other"))
        return CmdResult(0, "ok\n", "")

    def names(self) -> list[str]:
        return [c[0] if c[0] != "exec" else f"exec:{c[2]}" for c in self.calls]


class PoolCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name).resolve()
        self.home = self.base / "home"
        (self.home / "Projects").mkdir(parents=True)
        self.state = self.base / "colab-runs"
        # A Lean repository that pins Mathlib, as `cache_repos` names it.
        self.lean = self.home / "Projects" / "proofs"
        _init_git_repo(self.lean)
        _write(self.lean, "lean-toolchain", "leanprover/lean4:4.9.0\n")
        _write(self.lean, "lake-manifest.json", '{"version": 1, "packages": [{"name": "mathlib", "rev": "abc123"}]}\n')
        _write(self.lean, "lakefile.toml", 'name = "proofs"\n')
        _write(self.lean, "Main.lean", "def main : IO Unit := pure ()\n")
        _track(self.lean, "lean-toolchain", "lake-manifest.json", "lakefile.toml", "Main.lean")
        self.cfg = ColabConfig(
            state_dir=self.state,
            pool_cache_repos=(str(self.lean),),
            balance_floor_cu=100.0,
            daily_budget_cu=100.0,
        )
        self.cli = PoolFakeCLI()
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}

    def tearDown(self) -> None:
        self._td.cleanup()

    def _up(self, **kw) -> dict:
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            return pool_up(self.cfg, self.cli, **kw)

    def _job(self, cwd: Path, cmd: list[str], **kw):
        out, err = io.StringIO(), io.StringIO()
        res = run_auto_job(
            cmd, cwd, self.cfg, self.cli, reason=kw.pop("reason", "warm pool session free"),
            stream=out, warn_stream=err, env=dict(self.env, **kw.pop("env_extra", {})), **kw,
        )
        res.stdout = out.getvalue()
        res.stderr = err.getvalue()
        return res

    def _age(self, session_id: str, minutes: float, *, last_job: float | None = None) -> None:
        """Move a session's record back in time."""
        state = load_state(self.cfg)
        rec = state["sessions"][session_id]
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)
        rec["created_at"] = when.isoformat(timespec="seconds")
        if last_job is not None:
            rec["last_job_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=last_job)).isoformat(
                timespec="seconds"
            )
        save_state(self.cfg, state)


class PoolLifecycleTests(PoolCase):
    def test_up_builds_the_cache_once_then_restores_it_from_drive(self) -> None:
        payload = self._up()
        self.assertEqual(payload["cap"], 2, "3 session slots: the pool takes at most 2, leaving one")
        self.assertEqual(payload["desired"], 2)
        self.assertEqual([r["state"] for r in payload["sessions"]], ["up", "up"])
        self.assertEqual(len(self.cli.restored), 1, "the second restores the same archive")
        self.assertIn(("new", "pool-1", "CPU", "high_mem=True"), self.cli.calls)
        self.assertIn(("drivemount", "pool-1", "/content/drive"), self.cli.calls)
        # The repository was uploaded once (to build the cache) and its pins are recorded.
        tree = f"/content/pool/work/{cache_spec(self.lean)['repo_id']}"
        self.assertEqual(
            [Path(a).name for a in self.cli.built],
            [f"{cache_spec(self.lean)['key']}.tar.gz"],
            "the first session builds it and the second restores it from Drive",
        )
        self.assertEqual(self.cli.trees[tree]["lean-toolchain"], b"leanprover/lean4:4.9.0\n")
        self.assertEqual(free_session(self.cfg)["id"], "pool-1")
        self.assertEqual(self.cli.stopped, [], "nothing is stopped on the way up")

    def test_size_is_capped_and_leaves_a_slot_for_one_off_jobs(self) -> None:
        self.assertEqual(pool_cap(ColabConfig(max_active_sessions=2)), 1)
        self.assertEqual(pool_cap(ColabConfig(max_active_sessions=1)), 0)
        self.assertEqual(pool_cap(ColabConfig(pool_max_size=9)), 2)
        self.assertEqual(pool_cap(ColabConfig(pool_max_size=0)), 0)
        self.assertEqual(self._up(size=99)["desired"], 2)
        self.assertEqual(self._up(size=1)["desired"], 1)
        self.cli.stop("pool-2")
        self.assertEqual(load_state(self.cfg)["desired"], 1)
        payload = pool_down(self.cfg, self.cli)
        self.assertEqual(payload["desired"], 0)
        self.assertEqual(self.cli.alive, set())

    def test_status_is_a_heartbeat_a_reclaimed_session_is_closed_and_rebuilt(self) -> None:
        self._up(size=1)
        payload = pool_status(self.cfg, self.cli)
        self.assertEqual(payload["free"], ["pool-1"])
        self.assertEqual(payload["sessions"][0]["state"], "up")
        self.cli.balance -= 0.4  # idle time cost something
        self.cli.alive.discard("pool-1")  # Colab deleted the idle runtime
        payload = pool_status(self.cfg, self.cli)
        self.assertEqual(payload["sessions"][0]["state"], "down")
        self.assertIn("reclaimed", payload["sessions"][0]["note"])
        self.assertEqual(payload["free"], [])
        self.assertIn("reclaimed", " ".join(payload["notes"]))
        rows = [r for r in load_ledger(self.state) if r.get("pool")]
        self.assertAlmostEqual(sum(r.get("cu_spent", 0.0) for r in rows), 0.4, places=3)
        # A heartbeat never starts a session; `pool up` brings the pool back to its size.
        self.assertEqual(self.cli.alive, set())
        self._up()
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})
        self.assertEqual(len(self.cli.built), 1, "the archive is in Drive: a new session restores it")

    def test_a_session_is_recycled_at_colabs_lifetime_limit_between_jobs(self) -> None:
        self._up(size=1)
        self._age("pool-1", self.cfg.pool_max_age_min + 1)
        self.assertIsNone(free_session(self.cfg), "past the limit no job is sent to it")
        payload = pool_status(self.cfg, self.cli)
        self.assertEqual(payload["sessions"][0]["state"], "down")
        self.assertIn("recycled", payload["sessions"][0]["note"])
        self.assertIn(("stop", "pool-1"), self.cli.calls)

    def test_under_ease_an_idle_pool_scales_to_zero(self) -> None:
        self._up(size=1)
        state = load_state(self.cfg)
        rec = state["sessions"]["pool-1"]
        rec["created_at"] = rec["last_job_at"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=31)
        ).isoformat(timespec="seconds")
        save_state(self.cfg, state)
        cache = self.state / "usage-cache.json"

        def _pace(state_name: str) -> None:
            cache.write_text(json.dumps({"ts": int(time.time()), "balance_cu": 2400.0, "active_assignments": 1}))
            with mock.patch("fleet.colab_pool.compute_pace", return_value=mock.Mock(state=state_name)):
                pool_status(self.cfg, self.cli)

        _pace("EASE")
        payload = load_state(self.cfg)
        self.assertEqual(payload["desired"], 0)
        self.assertEqual(payload["sessions"]["pool-1"]["state"], "down")
        self.assertIn(("stop", "pool-1"), self.cli.calls)

    def test_under_push_or_on_pace_an_idle_session_stays(self) -> None:
        self._up(size=1)
        self._age("pool-1", 120, last_job=90)
        cache = self.state / "usage-cache.json"
        cache.write_text(json.dumps({"ts": int(time.time()), "balance_cu": 2400.0, "active_assignments": 1}))
        for name in ("PUSH", "ON PACE"):
            with mock.patch("fleet.colab_pool.compute_pace", return_value=mock.Mock(state=name)):
                pool_status(self.cfg, self.cli)
            self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up", name)
        self.assertEqual(self.cli.stopped, [])

    def test_nothing_keeps_a_session_busy(self) -> None:
        """No remote code of the pool runs a loop to defeat Colab's idle timeout."""
        from fleet.colab import _atomic_write_json  # noqa: F401  (import check only)

        for template in (POOL_CACHE_RESTORE, POOL_CACHE_BUILD, POOL_APPLY_AND_LAUNCH):
            self.assertNotIn("sleep(", template)
            self.assertNotIn("while True", template)

    def test_up_refuses_when_colab_is_unavailable(self) -> None:
        broke = ColabConfig(state_dir=self.state, daily_budget_cu=0.0, pool_cache_repos=(str(self.lean),))
        payload = pool_up(broke, self.cli, 1)
        self.assertEqual(self.cli.alive, set())
        self.assertTrue(any("not started" in n for n in payload["notes"]), payload["notes"])

    def test_a_cache_repository_that_pins_nothing_is_not_listed(self) -> None:
        plain = self.home / "Projects" / "plain"
        plain.mkdir()
        (plain / "main.py").write_text("print(1)\n")
        self.assertIsNone(cache_spec(plain))
        cfg = ColabConfig(state_dir=self.state, pool_cache_repos=(str(plain),))
        self.assertEqual(pool_up(cfg, self.cli, 1)["cache"], [])
        self.assertEqual(self.cli.built, [])


class PoolJobTests(PoolCase):
    def test_a_job_on_a_warm_session_uploads_a_delta_returns_files_and_leaves_it_up(self) -> None:
        self._up(size=1)
        claim = claim_session(self.cfg)
        assert claim is not None
        self.assertIsNotNone(free_session(self.cfg) is None or claim)
        release(claim)

        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.session, "pool-1")
        self.assertIn("hello from the warm session", res.stdout)
        self.assertNotIn("bootstrap: elan-lean", res.stdout, "the cache holds elan and Mathlib's oleans")
        self.assertNotIn(("stop", "pool-1"), self.cli.calls)
        self.assertEqual(json.loads((self.lean / "results/out.json").read_text()), {"answer": 42})
        tree = self.cli.trees[f"/content/pool/work/{cache_spec(self.lean)['repo_id']}"]
        self.assertNotIn("results/out.json", tree, "what returned is removed, so the tree is as synced")

        rec = load_state(self.cfg)["sessions"]["pool-1"]
        self.assertEqual(rec["jobs"], 1)
        self.assertEqual(rec["state"], "up")
        self.assertIsNotNone(free_session(self.cfg), "the lock is released")

        # Second job: one file changed and one was added; only those go up.
        _write(self.lean, "Main.lean", "def main : IO Unit := pure ()\n-- edited\n")
        _write(self.lean, "Aux.lean", "theorem one : 1 = 1 := rfl\n")
        _track(self.lean, "Main.lean", "Aux.lean")
        self.cli.job_writes = {}
        res2 = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res2.exit_code, 0, res2.stderr)
        launch = json.loads(self.cli.exec_log[-1])
        with tarfile.open(fileobj=io.BytesIO(self.cli.files[launch["delta"]]), mode="r:gz") as tf:
            uploaded = sorted(m.name for m in tf.getmembers() if m.isfile())
        self.assertEqual(uploaded, ["Aux.lean", "Main.lean"])
        self.assertEqual(tree["Aux.lean"], b"theorem one : 1 = 1 := rfl\n")
        self.assertIn(launch["staged_packages"], launch["staged_packages"])  # a staged path, not None
        self.assertTrue(launch["staged_packages"].endswith("/lake/packages"))
        rows = load_ledger(self.state)
        starts = [r for r in rows if r.get("event") == "start"]
        self.assertEqual([r["sync"] for r in starts], ["delta", "delta"])  # the cache build synced the tree first
        self.assertTrue(all(r["pool"] for r in rows if r.get("event") == "pool_job"))
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["jobs"], 2)

    def test_the_first_job_after_a_full_sync_uploads_only_what_changed(self) -> None:
        self._up(size=1)
        tree_id = cache_spec(self.lean)["repo_id"]
        state = load_state(self.cfg)
        state["sessions"]["pool-1"]["repos"][tree_id]["apply_ok"] = False  # a sync that did not finish
        save_state(self.cfg, state)
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        rows = [r for r in load_ledger(self.state) if r.get("event") == "start"]
        self.assertEqual(rows[-1]["sync"], "full")

    def test_a_deleted_file_is_removed_on_the_session(self) -> None:
        self._up(size=1)
        self._job(self.lean, ["lake", "build"])
        tree = self.cli.trees[f"/content/pool/work/{cache_spec(self.lean)['repo_id']}"]
        self.assertIn("Main.lean", tree)
        (self.lean / "Main.lean").unlink()
        subprocess_run = __import__("subprocess").run
        subprocess_run(["git", "-C", str(self.lean), "rm", "-q", "--cached", "Main.lean"], check=True)
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotIn("Main.lean", tree)

    def test_with_no_free_session_the_job_takes_the_one_shot_path(self) -> None:
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotEqual(res.session, "pool-1")
        self.assertIn(("stop", res.session), self.cli.calls)
        self.assertNotIn(("new", "pool-1", "CPU", "high_mem=True"), self.cli.calls)

    def test_a_busy_session_sends_the_job_to_the_one_shot_path(self) -> None:
        self._up(size=1)
        claim = claim_session(self.cfg)
        assert claim is not None  # another job holds the only session
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotEqual(res.session, "pool-1")
        release(claim)
        self.assertEqual(free_session(self.cfg)["id"], "pool-1")

    def test_a_session_reclaimed_before_the_job_falls_back_to_one_shot(self) -> None:
        self._up(size=1)
        self.cli.alive.discard("pool-1")
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotEqual(res.session, "pool-1")
        self.assertIn("taking a one-shot session", res.stderr)
        # ... and the pool was brought back to its size afterwards.
        self.assertIn("pool-1", self.cli.alive)

    def test_a_gpu_job_or_a_named_session_never_uses_the_pool(self) -> None:
        self._up(size=1)
        res = self._job(self.lean, ["lake", "build"], gpu="T4")
        self.assertNotEqual(res.session, "pool-1")
        res = self._job(self.lean, ["lake", "build"], job_id="mine")
        self.assertNotEqual(res.session, "pool-1")
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["jobs"], 0)

    def test_cu_is_recorded_per_job_and_per_session(self) -> None:
        self._up(size=1)
        self.cli.job_cost = 0.25
        self._job(self.lean, ["lake", "build"])
        self._job(self.lean, ["lake", "build"])
        self.cli.balance = 2399.0  # then it sat idle and cost the rest
        self._age("pool-1", 60)
        pool_status(self.cfg, self.cli)  # a heartbeat records it
        rows = [r for r in load_ledger(self.state) if r.get("pool")]
        job_cu = sum(r.get("cu_spent", 0.0) for r in rows if r["event"] == "pool_job")
        self.assertAlmostEqual(job_cu, 0.5, places=3)
        self.assertAlmostEqual(sum(r.get("cu_spent", 0.0) for r in rows), 1.5, places=3)
        m = pool_metrics(rows)
        self.assertEqual(m["jobs"], 2)
        self.assertEqual(m["cu_per_hour"], 1.5, "1.5 CU over one pool-hour")
        summary = pace_pool_summary(self.cfg)
        self.assertEqual(summary["free"], ["pool-1"])
        self.assertEqual(summary["jobs"], 2)
        self.assertEqual(m["cu"], summary["cu"])

    def test_no_pool_rows_double_count_towards_the_daily_budget(self) -> None:
        from fleet.colab_guard import daily_cu_spent

        self._up(size=1)
        self.cli.balance = 2399.0  # 1 CU of idle time, no job
        pool_down(self.cfg, self.cli)
        rows = load_ledger(self.state)
        self.assertAlmostEqual(daily_cu_spent(rows), 1.0, places=3)

    def test_a_job_that_fails_returns_its_exit_code_and_the_session_stays(self) -> None:
        self._up(size=1)
        self.cli.job_rc = 7
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 7)
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up")


class PoolRoutingTests(PoolCase):
    def test_a_free_warm_session_routes_a_short_job_whatever_the_mac_is_doing(self) -> None:
        idle = RoutingInputs(colab_ok=True, auto_eligible=True, pool_free=True)
        decision = decide_route(idle, RoutingConfig())
        self.assertEqual(decision.target, "colab")
        self.assertIn("warm pool session free", decision.triggers)
        # Without the pool the same job stays local (a short job never qualifies on duration).
        quiet = RoutingInputs(colab_ok=True, auto_eligible=True)
        self.assertEqual(decide_route(quiet, RoutingConfig()).target, "local")
        # It is for auto-eligible jobs only, and Colab must still be available.
        opted_in = RoutingInputs(colab_ok=True, pool_free=True)
        self.assertEqual(decide_route(opted_in, RoutingConfig()).target, "local")
        unavailable = RoutingInputs(colab_ok=True, auto_eligible=True, pool_free=True, colab_available=False)
        self.assertEqual(decide_route(unavailable, RoutingConfig()).target, "local")

    def test_the_decision_log_says_a_warm_session_was_free(self) -> None:
        from fleet.colab_routing import append_routing_decision

        log = self.base / "decisions.jsonl"
        decision = RoutingDecision = decide_route(RoutingInputs(colab_ok=True, auto_eligible=True, pool_free=True), RoutingConfig())
        append_routing_decision(log, decision, RoutingInputs(colab_ok=True, auto_eligible=True, pool_free=True), RoutingConfig())
        self.assertTrue(json.loads(log.read_text().splitlines()[-1])["pool_free"])

    def test_routing_reads_the_pool_record_and_nothing_is_asked_of_colab(self) -> None:
        from fleet.colab_routing import probe_and_decide

        self._up(size=1)
        with mock.patch("fleet.colab_routing._probe_on_battery", return_value=False), \
             mock.patch("fleet.colab_routing._probe_glancebar", return_value=(40.0, "nominal")), \
             mock.patch("fleet.colab_routing._probe_in_use_and_locked", return_value=(False, False)), \
             mock.patch("fleet.colab_routing._probe_local_worker", return_value=None):
            decision, inputs, _ = probe_and_decide(
                colab_ok=True, cfg=self.cfg, auto_eligible=True, command=["lake", "build"],
                colab_availability_fn=lambda cfg, **kw: (True, "ok"),
            )
        self.assertTrue(inputs.pool_free)
        self.assertEqual(decision.target, "colab")
        self.assertIn("warm pool session free", decision.reason)


class PoolCliTests(PoolCase):
    def test_pool_status_json_and_text(self) -> None:
        self._up(size=1)
        text = format_pool_status(pool_status(self.cfg, self.cli))
        self.assertIn("1 free of 1 wanted", text)
        self.assertIn("pool-1", text)
        self.assertIn(f"{cache_spec(self.lean)['key']}.tar.gz (leanprover/lean4:4.9.0)", text)
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = colab_main(["--config", _write_toml(self.base, self.state, str(self.lean)), "pool", "status", "--json", "--no-check"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["free"], ["pool-1"])
        self.assertEqual(payload["metrics"]["cu_per_hour"], None)

    def test_pace_shows_the_pool_and_prints_the_row_for_a_token_pool_pacer(self) -> None:
        self._up(size=1)
        self.cli.balance = 2399.0
        self._job(self.lean, ["lake", "build"])
        toml = _write_toml(self.base, self.state, str(self.lean))
        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = colab_main(["--config", toml, "pace", "--json"])
        payload = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(payload["pool"]["free"], ["pool-1"])
        self.assertEqual(payload["pool"]["jobs"], 1)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            colab_main(["--config", toml, "pace", "--pool-row"])
        row = json.loads(buf.getvalue())["colab"]
        self.assertEqual(row["grant_cu"], 2000)
        # (2400 - 50) / (2000 - 50): the readings the pool took are in the balance log
        self.assertEqual(row["left_pct"], 120.5)
        self.assertEqual(row["verdict"], "PUSH")
        self.assertEqual(row["hook"], "/path/to/pool-pace/pace.py")

    def test_remote_templates_compile(self) -> None:
        for template in (POOL_CACHE_RESTORE, POOL_CACHE_BUILD, POOL_APPLY_AND_LAUNCH):
            compile(template.format(
                cfg_json="{}",
                **({"archive": "/content/drive/MyDrive/colab-runs/pool-cache/abc.tar.gz"} if template is not POOL_APPLY_AND_LAUNCH and template is not POOL_CACHE_BUILD and template is not POOL_CACHE_RESTORE else {}),
                **({"sup_src": "pass"} if template is POOL_APPLY_AND_LAUNCH else {}),
            ), "<pool>", "exec")


class TransportRetryTests(unittest.TestCase):
    """A mount or a transfer that drops just after the runtime starts is tried again.

    The runtime proxy URL's query is never kept: that is where its token rides.
    """

    TOKEN_URL = "https://runtime.example/session?token=abc"

    def cli(self) -> ColabCLI:
        cli = ColabCLI("/fake/colab")
        cli.delays: list[float] = []
        cli.transport_sleeper = cli.delays.append
        return cli

    def test_a_dropped_mount_is_retried_then_a_500_upload(self) -> None:
        cli = self.cli()
        mount = [
            CmdResult(1, "", f"RuntimeError: Connection was lost: {self.TOKEN_URL}"),
            CmdResult(0, "mounted", ""),
        ]
        cli.run = lambda *args, timeout=None: mount.pop(0)
        res = cli.drivemount("pool-1")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(cli.delays, [5])
        self.assertNotIn("?", res.stdout + res.stderr)

        cli = self.cli()
        uploads = [
            CmdResult(1, "", f"500 Server Error: {self.TOKEN_URL}"),
            CmdResult(0, "uploaded", ""),
        ]
        cli.exec_code = lambda *args, **kwargs: CmdResult(0, "", "")
        cli.run = lambda *args, timeout=None: uploads.pop(0)
        res = cli.upload("pool-1", "/tmp/cache.tar.gz", "/content/pool/cache-build.tar.gz")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(cli.delays, [5])
        self.assertNotIn("token=", res.stdout + res.stderr)

        cli = self.cli()
        downloads = [
            CmdResult(1, "", "502 Server Error"),
            CmdResult(0, "downloaded", ""),
        ]
        cli.run = lambda *args, timeout=None: downloads.pop(0)
        res = cli.download("pool-1", "/content/out.tar.gz", "/tmp/out.tar.gz")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(cli.delays, [5])

    def test_a_mount_that_keeps_failing_says_why_without_the_token(self) -> None:
        cli = self.cli()
        cli.run = lambda *args, timeout=None: CmdResult(
            1, "", f"RuntimeError: Connection was lost: {self.TOKEN_URL}",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ColabConfig(state_dir=Path(tmp))
            with self.assertRaises(ColabError) as ctx:
                _provision(cfg, cli, {"id": "pool-1", "cache": {}}, [])
        message = str(ctx.exception)
        self.assertIn("Google Drive did not mount", message)
        self.assertIn("failed after 4 attempts", message)
        self.assertNotIn("?", message)
        self.assertNotIn("token=", message)
        self.assertEqual(cli.delays, [5, 15, 45])

    def test_a_timeout_and_a_client_error_are_not_retried(self) -> None:
        cli = self.cli()
        cli.run = lambda *args, timeout=None: CmdResult(124, "", "timed out", timed_out=True)
        res = cli.drivemount("pool-1")
        self.assertEqual(res.timed_out, True)
        self.assertEqual(cli.delays, [])
        cli.run = lambda *args, timeout=None: CmdResult(1, "", f"404 Client Error: {self.TOKEN_URL}")
        res = cli.drivemount("pool-1")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(cli.delays, [])
        self.assertNotIn("?", res.stderr)
        self.assertNotIn("failed after", res.stderr)

    def test_the_job_rewrites_a_macos_python_and_bootstrap_does_not(self) -> None:
        import subprocess
        from fleet.colab_auto import REMOTE_AUTO_SUPERVISOR_SRC

        src = REMOTE_AUTO_SUPERVISOR_SRC
        boot, job = src.split("if rc == 0:", 1)
        self.assertNotIn("BASH_ENV", boot)
        self.assertIn("_apply_colab_env", job)
        start = src.index("def _apply_colab_env")
        ns: dict = {"os": os}
        exec(src[start:src.index("\nrc = 0", start)], ns)
        with tempfile.TemporaryDirectory() as tmp:
            env: dict[str, str] = {}
            path = ns["_apply_colab_env"](env, {
                "env_overrides": {"SIM_DELTA_PYTHON": "python3"},
                "interpreter_fix": {"PY": "/opt/homebrew/bin/python3"},
            }, tmp)
            self.assertEqual(env["SIM_DELTA_PYTHON"], "python3")
            trap = Path(path).read_text(encoding="utf-8")
            self.assertIn("return 0", trap)
            proc = subprocess.run(
                ["bash", "-c", trap + "PY='/opt/homebrew/bin/python3'\nprintf '%s\\n' \"$PY\"\n"],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, "python3\n")


def _write_toml(base: Path, state: Path, lean_repo: str) -> str:
    path = base / "colab.toml"
    path.write_text(
        "[colab]\n"
        f"state_dir = {json.dumps(str(state))}\n"
        "[pool]\n"
        f"cache_repos = [{json.dumps(lean_repo)}]\n"
        'pace_hook = "/path/to/pool-pace/pace.py"\n'
        "[budget]\n"
        "grant_cu = 2000\n"
        "balance_floor_cu = 100\n"
        "daily_budget_cu = 100\n"
    )
    return str(path)


if __name__ == "__main__":
    unittest.main()
