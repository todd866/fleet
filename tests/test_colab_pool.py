"""Tests for the warm Colab pool (``fleet.colab_pool``) against a fake Colab backend.

No test starts a real session. ``PoolFakeCLI`` holds sessions, a Drive folder, each session's
work trees and a balance in memory, and answers the same remote code the real CLI runs.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from fleet.colab import DRIVE_CONSENT_RC, CmdResult, ColabCLI, ColabConfig, ColabError, UsageInfo, fetch_job, load_ledger, load_manifest, main as colab_main
from fleet import colab_pool
from fleet.colab_auto import classify_explicit_job, run_auto_job
from fleet.colab_pool import (
    POOL_APPLY_AND_LAUNCH,
    POOL_BUILD_ARCHIVE,
    POOL_BUILD_RESTORE,
    POOL_CACHE_BUILD,
    POOL_CACHE_RESTORE,
    cache_spec,
    _launch_provision,
    _provision,
    claim_session,
    format_pool_status,
    free_session,
    load_state,
    pool_tick,
    sample_pool_hours,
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
        self.mount_rc = 0
        self.hardware = {}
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
        self.build_archives: dict[str, dict[str, bytes]] = {}
        self.build_mtime: dict[str, int] = {}
        self.build_seq = 0
        self.build_hits: list[str] = []
        self.build_skips: list[str] = []
        self.build_restored: list[str] = []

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
        return CmdResult(self.mount_rc, "mounted" if not self.mount_rc else "", "")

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
        return CmdResult(0, "".join(f"[{s}] endpoint | Hardware: {self.hardware.get(s, 'None')}\n" for s in sorted(self.alive)), "")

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

    def exec_code(self, session: str, code: str, timeout: int = 600, *, hard_timeout: float | None = None) -> CmdResult:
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
            cfg = _cfg_in(code)
            if "archive" not in cfg:
                self.calls.append(("exec", session, "bootstrap"))
                self.bootstrap = cfg
                self._extract(self.files["/content/pool/cache-build.tar.gz"], cfg["tree"])
                return CmdResult(0, "bootstrapped", "")
            self.calls.append(("exec", session, "cache_build"))
            self.built.append(cfg["archive"])
            self.drive.add(cfg["archive"])
            self._extract(self.files["/content/pool/cache-build.tar.gz"], cfg["tree"])
            return CmdResult(0, "built key seconds=300\n", "")
        if "__POOL_BUILD_ARCHIVE__" in code:
            self.calls.append(("exec", session, "build_archive"))
            cfg = _cfg_in(code)
            tree = self.trees.get(cfg["work_root"], {})
            files = {
                rel: data
                for rel, data in tree.items()
                if rel.startswith(".lake/build/") or rel == "lake-manifest.json" or rel.endswith(".trace")
            }
            if not any(rel.startswith(".lake/build/") for rel in files):
                return CmdResult(0, "__POOL_BUILD__ archived=false reason=empty\n", "")
            size = sum(len(data) for data in files.values())
            if size > int(cfg["max_bytes"]):
                self.build_skips.append(cfg["archive"])
                return CmdResult(0, f"__POOL_BUILD__ archived=false reason=size bytes={size}\n", "")
            self.build_seq += 1
            self.build_archives[cfg["archive"]] = dict(files)
            self.build_mtime[cfg["archive"]] = self.build_seq
            folder = cfg["archive"].rsplit("/", 1)[0]
            same = [path for path in self.build_archives if path.rsplit("/", 1)[0] == folder]
            same.sort(key=lambda path: self.build_mtime.get(path, 0), reverse=True)
            for old in same[2:]:
                self.build_archives.pop(old, None)
                self.build_mtime.pop(old, None)
            return CmdResult(0, f"__POOL_BUILD__ archived=true bytes={size}\n", "")
        if "__POOL_BUILD_RESTORE__" in code:
            self.calls.append(("exec", session, "build_restore"))
            cfg = _cfg_in(code)
            folder = cfg["folder"].rstrip("/")
            prefix = cfg["key"] + "-"
            cands = [
                path
                for path in self.build_archives
                if path.rsplit("/", 1)[0] == folder and Path(path).name.startswith(prefix)
            ]
            if not cands:
                return CmdResult(0, "__POOL_BUILD__ restored=false reason=none\n", "")
            newest = max(cands, key=lambda path: self.build_mtime.get(path, 0))
            self.trees.setdefault(cfg["work_root"], {}).update(self.build_archives[newest])
            self.build_restored.append(newest)
            return CmdResult(0, f"__POOL_BUILD__ restored=true archive={Path(newest).name}\n", "")
        if 'CFG["delta"]' in code:
            self.calls.append(("exec", session, "launch"))
            cfg = _cfg_in(code)
            self.exec_log.append(json.dumps(cfg, sort_keys=True))
            pre = self.trees.get(cfg["work_root"], {})
            if any(rel.startswith(".lake/build/") for rel in pre):
                self.build_hits.append(cfg["work_root"])
            self._extract(self.files[cfg["delta"]], cfg["work_root"])
            tree = self.trees.setdefault(cfg["work_root"], {})
            for rel in cfg["removed"]:
                tree.pop(rel, None)
            self.job_cfg = cfg
            return CmdResult(0, "started pid=4242 removed=0\n", "")
        if "started pid=" in code and "/content/job.tar.gz" in code:
            self.calls.append(("exec", session, "launch"))  # the one-shot path
            self._extract(self.files["/content/job.tar.gz"], "/content/work")
            m = re.search(r"CFG = (.+)\n", code)
            payload = json.loads(ast.literal_eval(m.group(1))) if m else {}
            self.job_cfg = {"work_root": "/content/work", "out_dir": "/content/out", "job": payload}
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
        self._join_warm()
        self._td.cleanup()

    def _join_warm(self) -> None:
        from fleet.colab_pool import WARM_THREADS

        for thread in list(WARM_THREADS):
            thread.join(timeout=30)
        WARM_THREADS.clear()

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

    def assertFallback(self, stderr, command, reason):
        lines = [line for line in stderr.splitlines() if "not using the warm pool" in line]
        self.assertEqual(lines, [f"colab-run {command}: not using the warm pool: {reason}; starting a fresh runtime"])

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

    def test_refused_drive_bootstraps_once_and_reuses_local_builds(self):
        self.cli.mount_rc = DRIVE_CONSENT_RC
        up = self._up(size=1)
        self.assertEqual(up["free"], ["pool-1"])
        self.assertIs(up["sessions"][0]["drive"], False)
        self.assertIn("no Drive: builds kept in memory only", format_pool_status(up))

        # Run the real bootstrap commands in a checkout whose path differs from
        # /content/work. Stand-ins record which toolchain and Lake project they receive.
        script = next(s["script"] for s in self.cli.bootstrap["steps"] if s["name"] == "elan-lean")
        bindir = self.home / ".elan" / "bin"
        bindir.mkdir(parents=True)
        trace = self.base / "bootstrap.log"
        for name in ("elan", "lake"):
            tool = bindir / name
            tool.write_text('#!/bin/sh\necho "$PWD $(basename "$0") $*" >> "$TRACE"\n')
            tool.chmod(0o755)
        subprocess.run(["bash", "-c", script], cwd=self.lean, env=dict(self.env, TRACE=str(trace)), check=True)
        self.assertEqual(trace.read_text().splitlines(), [
            f"{self.lean} elan toolchain install leanprover/lean4:4.9.0",
            f"{self.lean} elan default leanprover/lean4:4.9.0",
            f"{self.lean} lake exe cache get",
        ])
        self.cli.job_writes = {".lake/build/Main.olean": b"compiled"}
        for _ in range(2):
            result = self._job(self.lean, ["lake", "build"])
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.session, "pool-1")
        self.assertEqual(self.cli.build_hits, [self.cli.bootstrap["tree"]])
        self._age("pool-1", 90, last_job=90)
        pool_tick(self.cfg, self.cli, routing_rows=[], jobs=[], heavy_status="")
        self.assertEqual(self.cli.stopped, ["pool-1"])
        for name in ("cache_status", "cache_restore", "cache_build", "build_restore", "build_archive"):
            self.assertNotIn("exec:" + name, self.cli.names())
        self.assertEqual(self.cli.names().count("drivemount"), 1)

    def test_size_is_capped_and_leaves_a_slot_for_one_off_jobs(self) -> None:
        self.assertEqual(pool_cap(ColabConfig(max_active_sessions=2)), 1)
        self.assertEqual(pool_cap(ColabConfig(max_active_sessions=1)), 0)
        self.assertEqual(pool_cap(ColabConfig(pool_max_size=9)), 2)
        self.assertEqual(pool_cap(ColabConfig(pool_max_size=9, max_runtimes=9, max_active_sessions=9)), 6)
        self.assertEqual(pool_cap(ColabConfig(pool_max_size=4, max_runtimes=6, max_active_sessions=8)), 4)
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

        for template in (POOL_CACHE_RESTORE, POOL_CACHE_BUILD, POOL_APPLY_AND_LAUNCH, POOL_BUILD_ARCHIVE, POOL_BUILD_RESTORE):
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
        self.assertNotIn("not using the warm pool", res.stderr)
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
        # The job itself is one-shot. A pool session is started afterwards for the next job.
        self._join_warm()
        self.assertIn(("new", "pool-1", "CPU", "high_mem=True"), self.cli.calls)
        self.assertTrue(all(call[2] == "CPU" for call in self.cli.calls if call[0] == "new"))

    def test_a_busy_session_sends_the_job_to_the_one_shot_path(self) -> None:
        self._up(size=1)
        claim = claim_session(self.cfg)
        assert claim is not None  # another job holds the only session
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotEqual(res.session, "pool-1")
        self.assertFallback(res.stderr, "auto", "no free pool session")
        self._join_warm()
        release(claim)
        self.assertEqual(free_session(self.cfg)["id"], "pool-1")

    def test_a_session_reclaimed_before_the_job_falls_back_to_one_shot(self) -> None:
        self._up(size=1)
        self.cli.alive.discard("pool-1")
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotEqual(res.session, "pool-1")
        self.assertFallback(res.stderr, "auto", "upload or launch failed (pool-1 was reclaimed before the job started)")
        # ... and the pool was brought back to its size afterwards.
        self.assertIn("pool-1", self.cli.alive)

    def test_auto_reports_the_classifiers_reason(self):
        self._up(size=1)
        cmd = ["unlisted-tool"]
        _, classification = classify_explicit_job(cmd, self.lean, self.cfg, self.env)
        self.assertFalse(classification.eligible)
        result = self._job(self.lean, cmd)
        self.assertFallback(result.stderr, "auto", f"not Colab-eligible ({classification.reason})")

    def test_a_gpu_job_or_a_named_session_never_uses_the_pool(self) -> None:
        self._up(size=1)
        res = self._job(self.lean, ["lake", "build"], gpu="T4")
        self.assertNotEqual(res.session, "pool-1")
        self.assertFallback(res.stderr, "auto", "GPU requested")
        res = self._job(self.lean, ["lake", "build"], job_id="mine")
        self.assertFallback(res.stderr, "auto", "named session requested")
        self.assertNotEqual(res.session, "pool-1")
        events = [json.loads(line) for line in (self.state / "pool/events.jsonl").read_text().splitlines()]
        self.assertEqual([(e["command"], e["reason"]) for e in events],
                         [("auto", "GPU requested"), ("auto", "named session requested")])
        self.assertEqual(load_manifest(self.state, "mine")["watcher_pid"], os.getpid())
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


class PoolSubmitTests(PoolCase):
    def _submit(self, job, *options, command=("lake", "build"), allow="Main.lean", expected_rc=0, source=None):
        out, err = io.StringIO(), io.StringIO()
        args = ["submit", "--dir", str(source or self.lean), "--job", job, "--allow", allow,
                "--json", *options, "--", *command]
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch("fleet.colab.ColabConfig.load", return_value=self.cfg),
              mock.patch("fleet.colab.ColabCLI", return_value=self.cli),
              mock.patch("sys.stdout", out), mock.patch("sys.stderr", err)):
            rc = colab_main(args)
        self.assertEqual(rc, expected_rc, err.getvalue())
        return json.loads(out.getvalue()) if rc == 0 else {}, err.getvalue()

    def test_slow_claim_rechecks_before_a_single_upload(self):
        self._up(size=1)
        timeout = CmdResult(124, "", "timeout", timed_out=True)
        self.cli.calls.clear()
        with mock.patch.object(self.cli, "status", side_effect=[timeout, CmdResult(0, "active", "")]) as status, \
             mock.patch.object(self.cli, "sessions", return_value=timeout):
            manifest, _ = self._submit("slow-claim")
        self.assertEqual(manifest["session"], "pool-1")
        self.assertEqual(status.call_args_list, [
            mock.call("pool-1", timeout=colab_pool.PROBE_S),
            mock.call("pool-1", timeout=colab_pool.CLAIM_CONFIRM_S),
        ])
        self.assertEqual(self.cli.names().count("upload"), 1)
        self.assertNotIn("new", self.cli.names())

    def test_unknown_claim_cannot_authorize_an_upload(self):
        self._up(size=1)
        claim = claim_session(self.cfg)
        self.assertIsNotNone(claim)
        self.addCleanup(colab_pool.release, claim)
        timeout = CmdResult(124, "", "timeout", timed_out=True)
        for last in [timeout, CmdResult(0, "session not found", ""), CmdResult(1, "", "unknown")]:
            with self.subTest(last=last), \
                 mock.patch.object(self.cli, "status", side_effect=[timeout, last]) as status, \
                 mock.patch.object(self.cli, "sessions", return_value=timeout), \
                 self.assertRaisesRegex(colab_pool.PoolUnavailable, "could not confirm liveness"):
                colab_pool._require_live_claim(self.cfg, self.cli, claim)
            self.assertEqual(status.call_count, 2)
            self.assertEqual(claim.rec["state"], "up")

    def test_cpu_submit_uses_the_warm_runtime_and_only_the_allowed_bundle(self):
        self._up(size=1)
        for job, options in (("implicit", []), ("explicit", ["--gpu", "CPU"])):
            with self.subTest(job=job):
                self.cli.calls.clear()
                manifest, message = self._submit(job, *options)
                self.assertEqual(manifest["session"], "pool-1")
                self.assertEqual(manifest["status"], "running")
                self.assertIn("ran on warm pool session pool-1", message)
                self.assertNotIn("not using the warm pool", message)
                self.assertNotIn("new", self.cli.names())
                self.assertNotIn("exec:watch", self.cli.names())
                self.assertEqual(list(self.cli.trees[self.cli.job_cfg["work_root"]]), ["Main.lean"])
                self.assertTrue(self.cli.job_cfg["cached_build"].endswith("/.lake/build"))
                self.assertIsNone(claim_session(self.cfg))

                # A finished fetch releases the slot. Subsequent commands still address this
                # job's private output directory and a late stop cannot stop a newer owner.
                from fleet.colab import fetch_job, load_manifest, stop_job
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    for name, data in (("out/exit_code", b"17"), ("out/result", b"answer"),
                                       ("checkpoints/step", b"3")):
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        tf.addfile(member, io.BytesIO(data))
                self.cli.return_tar["pool-1"] = buf.getvalue()
                dest = fetch_job(job, self.cfg, self.cli)
                self.assertEqual((dest / "result").read_bytes(), b"answer")
                self.assertEqual((dest.parent / "checkpoints/step").read_bytes(), b"3")
                self.assertEqual(load_manifest(self.state, job)["exit_code"], 17)
                self.assertIn(("download", "pool-1", self.cli.job_cfg["submit_root"] + "/out.tar.gz"),
                              self.cli.calls)
                other = claim_session(self.cfg)
                self.assertIsNotNone(other)
                try:
                    stop_job(job, self.cfg, self.cli, kill=True, fetch_before_stop=False)
                    self.assertIsNone(claim_session(self.cfg))
                    self.assertNotIn("stop", self.cli.names())
                finally:
                    release(other)

    def test_submitted_supervisor_watch_and_fetch_with_real_artifacts(self):
        self._check_real_artifacts(collect_in_tick=False)

    def test_tick_collects_real_supervisor_artifacts_before_a_late_fetch(self):
        self._check_real_artifacts(collect_in_tick=True)

    def _check_real_artifacts(self, *, collect_in_tick):
        from fleet.colab import fetch_job, watch_job

        self._up(size=1)
        _write(self.lean, "compute.py", """import os
from pathlib import Path
assert os.environ["COLAB_RUN_RESUME"] == "0"
assert not Path("lakefile.toml").exists()
assert Path(".lake/build/restored").read_text() == "warm"
Path(os.environ["COLAB_RUN_OUT"], "answer").write_text("42")
Path(os.environ["COLAB_RUN_CHECKPOINT_DIR"], "step").write_text("3")
print("computed answer")
raise SystemExit(17)
""")
        self.env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + self.env["PATH"]
        runtime = self.base / "content"
        spec = cache_spec(self.lean)
        (runtime / "pool/cache" / spec["key"] / "lake/packages").mkdir(parents=True)
        _write(runtime / "pool/work" / spec["repo_id"], ".lake/build/restored", "warm")
        original_exec = self.cli.exec_code

        def execute(session, code, timeout=600, **kwargs):
            if 'CFG["delta"]' in code:
                delta = _cfg_in(code)["delta"]
                path = runtime / Path(delta).relative_to("/content")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(self.cli.files[delta])
                # Reap the real supervisor in the test's simulated runtime.
                code += "\nassert sup.wait(timeout=10) == 17\n"
            elif not code.startswith("JOB_ROOT = "):
                return original_exec(session, code, timeout=timeout, **kwargs)
            proc = subprocess.run([sys.executable, "-c", code.replace("/content", str(runtime))],
                                  capture_output=True, text=True, timeout=15)
            return CmdResult(proc.returncode, proc.stdout, proc.stderr)

        def download(session, remote_path, local_path, timeout):
            Path(local_path).write_bytes(Path(remote_path.replace("/content", str(runtime))).read_bytes())
            return CmdResult(0, "", "")

        with mock.patch.object(self.cli, "exec_code", execute), mock.patch.object(self.cli, "download", download):
            manifest, _ = self._submit("artifacts", command=("python3", "compute.py"), allow="compute.py")
            self.assertEqual(manifest["session"], "pool-1")
            log = io.StringIO()
            self.assertEqual(watch_job("artifacts", self.cfg, self.cli, stream=log), (True, 17))
            self.assertIn("computed answer", log.getvalue())
            self.cli.balance -= 0.25
            if collect_in_tick:
                result = pool_tick(self.cfg, self.cli, routing_rows=[], heavy_status="", jobs=[])
                self.assertFalse(result["demand_now"])
                self.assertTrue(load_manifest(self.state, "artifacts")["pool_released_at"])
            dest = fetch_job("artifacts", self.cfg, self.cli)
            self.assertEqual((dest / "answer").read_text(), "42")
            self.assertEqual((dest.parent / "checkpoints/step").read_text(), "3")
            self.assertEqual((dest / "exit_code").read_text().strip(), "17")
            self.assertEqual(free_session(self.cfg)["id"], "pool-1")
            self.assertEqual(pool_metrics(load_ledger(self.state))["cu_jobs"], 0.25)

    def _finished_archive(self, job, rc):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, value in (("out/exit_code", str(rc)), ("out/run.log", job), ("checkpoints/step", "3")):
                data = value.encode()
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tf.addfile(member, io.BytesIO(data))
        return buf.getvalue()

    def _tick_with_exits(self, exits, *, now=None):
        original = self.cli.exec_code

        def execute(session, code, timeout=600, *, hard_timeout=None):
            if "SUBMIT_EXIT" in code:
                self.assertEqual(timeout, colab_pool.PROBE_S)
                self.assertEqual(hard_timeout, timeout)
                self.cli.calls.append(("probe_exit", session))
                return CmdResult(0, exits.get(session, ""), "")
            if "tarfile.open(JOB_ROOT" in code:
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, colab_pool.TICK_FETCH_S)
                self.assertEqual(hard_timeout, timeout)
            return original(session, code, timeout=timeout, hard_timeout=hard_timeout)

        with mock.patch.object(self.cli, "exec_code", execute):
            return pool_tick(self.cfg, self.cli, now=now, routing_rows=[], jobs=[], heavy_status="")

    def test_tick_collects_completed_job_once_and_preserves_running_claim(self):
        self._up(size=2)
        done, _ = self._submit("done")
        running, _ = self._submit("running")
        self.cli.return_tar[done["session"]] = self._finished_archive("done", 17)
        exits = {done["session"]: f"SUBMIT_EXIT 17 {int(time.time())}"}
        self.cli.calls.clear()
        result = self._tick_with_exits(exits)
        self.assertEqual(self.cli.names().count("probe_exit"), 2)
        self.assertEqual(result["pressure"], 1)
        self.assertEqual(result["free"], [done["session"]])
        self.assertNotIn("pool_released_at", load_manifest(self.state, running["job_id"]))
        self._tick_with_exits(exits)
        dest = fetch_job("done", self.cfg, self.cli)
        self.assertEqual((dest / "run.log").read_text(), "done")
        self.assertEqual((dest.parent / "checkpoints/step").read_text(), "3")
        self.assertEqual(load_manifest(self.state, "done")["exit_code"], 17)
        self.assertEqual(self.cli.names().count("download"), 1)
        self.assertEqual(len([r for r in load_ledger(self.state) if r["event"] == "pool_job"]), 1)

    def test_tick_sweeps_only_owned_one_shots_and_preserves_live_gpu_work(self):
        self.cfg.max_runtimes = 12  # All twelve simulated jobs must coexist for this sweep.
        now = dt.datetime.now(dt.timezone.utc)
        epoch = int(now.timestamp())
        for name in ("running", "young", "finished", "fetched", "partial", "gpu", "gpu-done",
                     "orphan", "attached", "legacy", "stopped", "reclaimed"):
            manifest, _ = self._submit(name, "--no-pool")
            if name in ("gpu", "gpu-done", "orphan", "attached", "legacy"):
                manifest["auto"] = True
                if name != "legacy":
                    manifest["watcher_pid"] = os.getpid() if name == "attached" else 99999999
            if name == "gpu":
                self.cli.hardware[name] = "L4"  # Live hardware also guards a mismatched manifest.
            if name == "gpu-done":
                manifest["gpu"] = "L4"
            if name in ("fetched", "partial"):
                manifest.update(fetched_at=now.isoformat(), fetched_exit_code=0 if name == "fetched" else None)
            if name == "stopped":
                manifest["stopped_at"] = now.isoformat()
            colab_pool.save_manifest(self.state, name, manifest)
            self.cli.return_tar[name] = self._finished_archive(name, 0)

        self.cli.alive.discard("reclaimed")
        self.cli.alive.add("other-machine")
        exits = {s: f"SUBMIT_EXIT 0 {epoch - 3600}" for s in ("finished", "fetched", "partial", "gpu-done")}
        exits["young"] = f"SUBMIT_EXIT 0 {epoch - 3599}"
        self.cli.calls.clear()
        self._tick_with_exits(exits, now=now)
        self._tick_with_exits(exits, now=now)
        self.assertCountEqual(self.cli.stopped, ["orphan", "gpu-done", "finished", "partial"])
        self.assertEqual((self.state / "finished/out/run.log").read_text(), "finished")
        self.assertTrue((self.state / "orphan/return.tar.gz").is_file())
        for sid in ("other-machine", "stopped", "reclaimed", "attached", "legacy"):
            self.assertFalse(any(sid in call for call in self.cli.calls), sid)
        ledger = load_ledger(self.state)
        self.assertCountEqual([r["job"] for r in ledger if r["event"] == "orphan_stopped"], ["orphan", "gpu-done"])
        self.assertCountEqual([r["job"] for r in ledger if r["event"] == "finished_unfetched_stopped"],
                              ["finished", "partial"])
        self.assertIsNone(load_manifest(self.state, "running").get("stopped_at"))

    def test_one_shot_retries_stop_after_successful_fetch(self):
        manifest, _ = self._submit("retry", "--no-pool")
        self.cli.return_tar["retry"] = self._finished_archive("retry", 7)
        exits = {"retry": f"SUBMIT_EXIT 7 {int(time.time()) - 3601}"}
        with mock.patch.object(self.cli, "stop", return_value=CmdResult(124, "", "", timed_out=True)):
            self._tick_with_exits(exits)
        pending = load_manifest(self.state, manifest["job_id"])
        self.assertEqual(pending["fetched_exit_code"], 7)
        self.assertNotIn("stopped_at", pending)
        self._tick_with_exits(exits)
        self.assertEqual(self.cli.stopped, ["retry"])
        self.cli.calls.clear()
        self.assertEqual((fetch_job("retry", self.cfg, self.cli) / "run.log").read_text(), "retry")
        self.assertEqual(self.cli.calls, [])

    def test_one_shot_sweep_shares_one_deadline_and_deferred_jobs_get_a_turn(self):
        self.cfg.max_runtimes = 3
        for name in ("stale-a", "stale-b", "stale-c"):
            self._submit(name, "--no-pool")
        elapsed = 0
        visited = []
        def slow_probe(session, code, *, timeout, hard_timeout):
            nonlocal elapsed
            self.assertIn("SUBMIT_EXIT", code)
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, colab_pool.PROBE_S)
            self.assertEqual(timeout, hard_timeout)
            elapsed += timeout
            visited.append(session)
            return CmdResult(124, "", "", timed_out=True)

        with (mock.patch.object(colab_pool, "SWEEP_S", 7), mock.patch("time.monotonic", side_effect=lambda: elapsed),
              mock.patch.object(self.cli, "exec_code", slow_probe)):
            pool_tick(self.cfg, self.cli, routing_rows=[], jobs=[], heavy_status="")
            self.assertEqual(elapsed, 7)
            self.assertEqual(len(set(visited)), 2)
            pool_tick(self.cfg, self.cli, routing_rows=[], jobs=[], heavy_status="")
            self.assertEqual(elapsed, 14)
            self.assertEqual(len(set(visited)), 3)
        self.assertEqual(self.cli.stopped, [])

    def test_no_drive_submit_on_prepared_repo_uses_only_allowed_inputs(self):
        self.cli.mount_rc = 1
        self._up(size=1)
        manifest, _ = self._submit("scoped")
        payload = self.cli.job_cfg
        self.assertEqual(manifest["session"], "pool-1")
        self.assertEqual(list(self.cli.trees[payload["work_root"]]), ["Main.lean"])
        self.assertTrue(payload["local_packages"].endswith("/.lake/packages"))
        self.assertTrue(payload["cached_build"].endswith("/.lake/build"))
        self.assertNotIn("exec:cache_status", self.cli.names())

    def test_tick_retries_corrupt_download_then_releases_with_diagnostic(self):
        self._up(size=1)
        self._submit("abandoned")
        exits = {"pool-1": f"SUBMIT_EXIT 0 {int(time.time())}"}
        for attempt in (1, 2, 3):
            result = self._tick_with_exits(exits)
            self.assertFalse(result["demand_now"])
            m = load_manifest(self.state, "abandoned")
            self.assertEqual(m["pool_fetch_failures"], attempt)
            self.assertEqual(bool(m.get("pool_released_at")), attempt == 3)
        self.assertEqual(m["status"], "finished-unfetched")
        self.assertEqual(m["exit_code"], 0)
        rows = [r for r in load_ledger(self.state) if r["event"] == "pool_job"]
        self.assertEqual([r["status"] for r in rows], ["finished-unfetched"])
        self.assertIsNotNone(claim_session(self.cfg))
        self.cli.calls.clear()
        with self.assertRaisesRegex(ColabError, "outputs were left uncollected.*runtime was recycled"):
            fetch_job("abandoned", self.cfg, self.cli)
        self.assertEqual(self.cli.calls, [])

    def test_tick_uses_actual_finish_time_for_one_hour_cutoff(self):
        self._up(size=1)
        self._submit("old")
        now = dt.datetime.now(dt.timezone.utc)
        self._tick_with_exits({"pool-1": f"SUBMIT_EXIT 9 {int(now.timestamp()) - 3600}"}, now=now)
        m = load_manifest(self.state, "old")
        self.assertEqual((m["status"], m["pool_fetch_failures"]), ("finished-unfetched", 1))

    def test_tick_defers_another_download_at_the_shared_deadline(self):
        self._up(size=2)
        jobs = [self._submit(name)[0] for name in ("first", "second")]
        exits = {m["session"]: f"SUBMIT_EXIT 0 {int(time.time())}" for m in jobs}
        original = self.cli.download
        elapsed = 0

        def download(session, remote_path, local_path, timeout):
            nonlocal elapsed
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, colab_pool.TICK_FETCH_S)
            elapsed += colab_pool.TICK_FETCH_S
            return original(session, remote_path, local_path, timeout)

        with mock.patch("time.monotonic", side_effect=lambda: elapsed), mock.patch.object(self.cli, "download", download):
            self._tick_with_exits(exits)
        self.assertEqual(self.cli.names().count("download"), 1)
        for m in jobs:
            self.cli.return_tar[m["session"]] = self._finished_archive(m["job_id"], 0)
        self._tick_with_exits(exits)
        for m in jobs:
            self.assertEqual(load_manifest(self.state, m["job_id"])["status"], "finished")

    def test_tick_does_not_wait_for_an_interactive_job_operation(self):
        self._up(size=1)
        self._submit("fetching")
        from fleet.colab import _job_lock
        with _job_lock(self.cfg, "fetching") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self._tick_with_exits({})
        self.assertEqual(result["free"], [])
        self.assertNotIn("probe_exit", self.cli.names())

    def test_dead_session_is_closed_once_and_old_job_cannot_release_new_claim(self):
        self._up(size=1)
        self._submit("lost")
        self.cli.alive.clear()
        self._tick_with_exits({})
        m = load_manifest(self.state, "lost")
        self.assertEqual(m["status"], "session_lost")
        self.assertTrue(m["pool_released_at"])
        self._up(size=1)
        self._submit("replacement")
        self._tick_with_exits({})
        self.assertIsNone(free_session(self.cfg))
        with self.assertRaisesRegex(ColabError, "recycled"):
            fetch_job("lost", self.cfg, self.cli)

    def test_resume_cannot_expose_a_running_submission_to_replay(self):
        from fleet.colab import resume_job
        self._up(size=1)
        self._submit("once")
        self.cli.calls.clear()
        with self.assertRaisesRegex(ColabError, "already has a pool submission"):
            resume_job("once", self.cfg, self.cli)
        self.assertNotIn("new", self.cli.names())
        self.assertIsNone(free_session(self.cfg))

    def test_unconfirmed_dispatch_never_replays_submit_or_auto(self):
        for mode in ("submit", "auto"):
            with self.subTest(mode=mode):
                self._up(size=1)
                self.cli.calls.clear()
                original = self.cli.exec_code
                def lost_reply(session, code, **kw):
                    result = original(session, code, **kw)
                    return CmdResult(124, "", "reply lost", True) if 'CFG["delta"]' in code else result

                with mock.patch.object(self.cli, "exec_code", lost_reply):
                    if mode == "submit":
                        self._submit("ambiguous", expected_rc=2)
                    else:
                        with self.assertRaisesRegex(ColabError, "remote launch failed"):
                            self._job(self.lean, ["lake", "build"])
                self.assertEqual(self.cli.names().count("exec:launch"), 1)
                self.assertFalse(any(c[0] == "new" and c[1] != "pool-1" for c in self.cli.calls))
                self.assertFalse((self.state / "pool/locks/pool-1.lock").exists())

    def test_submit_upload_guards_before_pool_or_fallback(self):
        self._up(size=1)
        for name in ("medical/notes", "health/record", "peer_review/draft", ".env", "input.py"):
            with self.subTest(name=name):
                _write(self.lean, name, "AKIA" + "A" * 16 if name == "input.py" else "sample")
                self.cli.calls.clear()
                self._submit("guarded", allow=name, expected_rc=2)
                self.assertNotIn("upload", self.cli.names())
                self.assertNotIn("new", self.cli.names())
                self.assertIsNotNone(free_session(self.cfg))

    def test_explicit_source_directory_cannot_hide_a_protected_subtree(self):
        self._up(size=1)
        for subtree in ("medical", "health", "secrets", "peer_review"):
            source = self.lean / subtree / "nested"
            _init_git_repo(source)
            _write(source, "Main.lean", "def value := 1")
            self.cli.calls.clear()
            self._submit("protected-root", expected_rc=2, source=source)
            self.assertNotIn("upload", self.cli.names())
            self.assertNotIn("new", self.cli.names())

    def test_upload_connection_loss_recovers_on_the_claimed_session(self):
        self._up(size=1)
        self.cli.calls.clear()
        delays = []
        upload = self.cli.upload

        def run(verb, flag, session, src, dst, *, timeout):
            self.assertEqual((verb, flag, session), ("upload", "-s", "pool-1"))
            if len(delays) < 2:
                return CmdResult(1, "", "RuntimeError: Connection was lost.")
            return upload(session, src, dst)

        with (mock.patch.object(self.cli, "upload", ColabCLI.upload.__get__(self.cli)),
              mock.patch.object(self.cli, "run", side_effect=run) as attempts,
              mock.patch.object(self.cli, "transport_sleeper", delays.append)):
            manifest, message = self._submit("recovered")
        self.assertEqual(manifest["session"], "pool-1")
        self.assertEqual(attempts.call_count, 3)
        self.assertEqual(delays, [5, 15])
        self.assertNotIn("new", self.cli.names())
        self.assertNotIn("not using the warm pool", message)

    def test_pre_dispatch_failure_releases_claim_and_launches_only_once(self):
        self._up(size=1)
        self.cli.calls.clear()
        original = self.cli.upload

        def upload(session, *args, **kwargs):
            if session == "pool-1":
                raise OSError("upload interrupted\nconnection closed")
            return original(session, *args, **kwargs)

        with mock.patch.object(self.cli, "upload", upload):
            manifest, message = self._submit("fallback")
        self.assertFallback(message, "submit", "upload or launch failed (upload interrupted connection closed)")
        event = json.loads((self.state / "pool/events.jsonl").read_text())
        self.assertEqual((event["command"], event["event"]), ("submit", "fallback"))
        self.assertEqual(event["reason"], "upload or launch failed (upload interrupted connection closed)")
        self.assertEqual(manifest["session"], "fallback")
        self.assertEqual(self.cli.names().count("exec:launch"), 1)
        self.assertIsNotNone(free_session(self.cfg))

    def test_stale_process_release_cannot_drop_a_successor(self):
        self._up(size=1)
        first = claim_session(self.cfg)
        release(first)
        self._submit("successor")
        release(first)
        self.assertIsNone(free_session(self.cfg))

    def test_watch_disconnect_after_tick_fetch_cannot_resume_completed_job(self):
        from fleet.colab import watch_job
        self._up(size=1)
        m, _ = self._submit("watched")
        sid = m["session"]
        self.cli.return_tar[sid] = self._finished_archive("watched", 7)

        def disconnect(*args, **kwargs):
            self._tick_with_exits({sid: f"SUBMIT_EXIT 7 {int(time.time())}"})
            self.cli.alive.clear()
            return CmdResult(1, "", "disconnected")

        self.cli.calls.clear()
        with mock.patch.object(self.cli, "exec_code_stream", disconnect):
            result = watch_job("watched", self.cfg, self.cli, stream=io.StringIO())
        self.assertEqual(result, (True, 7))
        self.assertNotIn("new", self.cli.names())
        self.assertTrue(load_manifest(self.state, "watched")["pool_released_at"])

    def test_missing_executable_writes_log_and_exit_code_on_both_runtimes(self):
        from fleet.colab import REMOTE_LAUNCH_TEMPLATE
        from fleet.colab_auto import REMOTE_AUTO_SUPERVISOR_SRC

        for pooled in (False, True):
            with self.subTest(pooled=pooled):
                root = self.base / ("warm" if pooled else "fresh")
                root.mkdir()
                archive = root / "job.tar.gz"
                with tarfile.open(archive, "w:gz"):
                    pass
                cmd = ["missing-colab-test-program"]
                if pooled:
                    job = {"job_id": "test", "cmd": cmd, "submit_root": str(root / "pool/job"),
                           "work_root": str(root / "pool/job/work"), "out_dir": str(root / "pool/job/out")}
                    launch = POOL_APPLY_AND_LAUNCH.format(
                        cfg_json=json.dumps(dict(job=job, delta=str(archive), **job)), sup_src=REMOTE_AUTO_SUPERVISOR_SRC)
                    out = Path(job["out_dir"])
                else:
                    launch = REMOTE_LAUNCH_TEMPLATE.format(job_id="test", cmd=cmd, requirements_file=None,
                                                           pip_packages=[], drive_checkpoint_dir=None,
                                                           drive_out_dir=None, force_resume=False)
                    out = root / "out"
                proc = subprocess.run([sys.executable, "-c", launch.replace("/content", str(root))
                                       + "\nassert sup.wait(timeout=10) == 127\n"],
                                      capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual((out / "exit_code").read_text().strip(), "127")
                self.assertIn(cmd[0], (out / "run.log").read_text())

    def test_stop_after_partial_fetch_cannot_report_complete_outputs(self):
        from fleet.colab import save_manifest, stop_job
        self._up(size=1)
        self._submit("partial")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            tf.addfile(tarfile.TarInfo("out/run.log"))
        self.cli.return_tar["pool-1"] = buf.getvalue()
        fetch_job("partial", self.cfg, self.cli)
        m = load_manifest(self.state, "partial")
        self.assertTrue(m["fetched_at"])
        self.assertNotIn("pool_released_at", m)
        m.update(status="finished", exit_code=0)  # A watcher subsequently observed completion.
        save_manifest(self.state, "partial", m)
        stop_job("partial", self.cfg, self.cli, kill=True, fetch_before_stop=False)
        with self.assertRaisesRegex(ColabError, "outputs were left uncollected"):
            fetch_job("partial", self.cfg, self.cli)

    def test_an_archive_cannot_replace_its_jobs_manifest(self):
        self._up(size=1)
        m, _ = self._submit("bad-archive")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            member = tarfile.TarInfo("manifest.json")
            member.size = 2
            tf.addfile(member, io.BytesIO(b"{}"))
        self.cli.return_tar["pool-1"] = buf.getvalue()
        self._tick_with_exits({"pool-1": f"SUBMIT_EXIT 0 {int(time.time())}"})
        current = load_manifest(self.state, "bad-archive")
        self.assertEqual(current["pool_token"], m["pool_token"])
        self.assertEqual(current["pool_fetch_failures"], 1)
        self.assertIsNone(free_session(self.cfg))

    def test_submit_and_tick_recover_interrupted_launch_and_release(self):
        from fleet.colab import save_manifest
        self._up(size=1)
        m, _ = self._submit("interrupted")
        m["status"] = "launching"
        save_manifest(self.state, "interrupted", m)
        self._tick_with_exits({"pool-1": "SUBMIT_NO_PID"})
        self.assertIn("pool-1", self.cli.stopped)
        m = load_manifest(self.state, "interrupted")
        self.assertTrue(m["pool_released_at"])
        path = self.state / "pool/locks/pool-1.lock"
        path.write_text("submit " + m["pool_token"])
        self._tick_with_exits({})
        self.assertFalse(path.exists())

    def test_lost_pool_submit_can_resume_before_the_next_tick(self):
        from fleet.colab import resume_job
        self._up(size=1)
        self._submit("lost-resume")
        self.cli.alive.clear()
        self.cli.calls.clear()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            m = resume_job("lost-resume", self.cfg, self.cli)
        self.assertFallback(err.getvalue(), "submit", "resumed or retried job")
        self.assertEqual(m["attempt"], 2)
        self.assertNotIn("pool_token", m)
        self.assertEqual(self.cli.names().count("new"), 1)
        self.assertFalse((self.state / "pool/locks/pool-1.lock").exists())

    def test_options_requesting_a_dedicated_runtime(self):
        self.cfg.max_runtimes = 12  # One warm runtime plus the eleven detached submissions below.
        self._up(size=1)
        subprocess.run(["git", "-C", str(self.lean), "commit", "-qm", "fixture"], check=True)
        _write(self.lean, "requirements.txt", "")
        for index, (options, reason) in enumerate((
            (["--gpu", "T4"], "GPU requested"),
            (["--no-pool"], "--no-pool"),
            (["--high-mem"], "high-mem"),
            (["--drive"], "Drive/durable checkpoints requested"),
            (["--drive-dir", "checkpoints"], "Drive/durable checkpoints requested"),
            (["--est-cu", "5"], "est-cu >= 5"),
            (["--est-cu", "5", "--no-drive"], "est-cu >= 5"),
            (["--max-restarts", "3"], "--max-restarts requested"),
            (["--git-ref", "HEAD"], "--git-ref"),
            (["--requirements", "requirements.txt"], "--requirements"),
            (["--pip", "numpy"], "--pip"),
        )):
            with self.subTest(options=options):
                self.cli.calls.clear()
                job = f"dedicated-{index}"
                manifest, message = self._submit(job, *options)
                self.assertEqual(manifest["session"], job)
                self.assertIn("new", self.cli.names())
                self.assertFallback(message, "submit", reason)
                self.assertNotIn("ran on warm pool", message)

    def test_ineligible_scope_keeps_explicit_submit_guard_and_route(self):
        self._up(size=1)
        _write(self.lean, "peer_review/draft.md", "draft")
        _track(self.lean, "peer_review/draft.md")
        self.cli.calls.clear()
        _, classification = classify_explicit_job(["lake", "build"], self.lean, self.cfg, self.env)
        self.assertFalse(classification.eligible)
        manifest, message = self._submit("public-input")
        self.assertFallback(message, "submit", f"not Colab-eligible ({classification.reason})")
        self.assertEqual(manifest["session"], "public-input")
        self.assertEqual(manifest["uploaded_files"], ["Main.lean"])
        self.assertFalse(any(c[:2] == ("upload", "pool-1") for c in self.cli.calls))

    def test_eligible_non_git_scope_gets_a_fresh_runtime(self):
        self.cfg.max_runtimes = 3  # A warm session, a detached submit and an auto job.
        self._up(size=1)
        source = self.home / ".local/state/simulation"
        _write(source, "compute.py", "print(1)\n")
        cmd = ["python3", "compute.py"]
        manifest, message = self._submit("simulation", source=source, allow="compute.py", command=cmd)
        self.assertEqual(manifest["session"], "simulation")
        self.assertFallback(message, "submit", "not inside a git work tree")
        result = self._job(source, cmd)
        self.assertFallback(result.stderr, "auto", "not inside a git work tree")

    def test_busy_pool_falls_through_without_waiting_or_starting_another_pool_session(self):
        self._up(size=1)
        other = claim_session(self.cfg)
        self.assertIsNotNone(other)
        try:
            self.cli.calls.clear()
            manifest, message = self._submit("busy")
            self.assertFallback(message, "submit", "no free pool session")
            self.assertEqual(manifest["session"], "busy")
            self.assertEqual([c[1] for c in self.cli.calls if c[0] == "new"], ["busy"])
        finally:
            release(other)

    def test_dedicated_submit_waits_for_a_slot_and_does_not_overbook(self):
        self._up(size=1)
        self._submit("first", "--no-pool")
        self.cli.calls.clear()

        def finish_first(delay):
            self.assertGreater(delay, 0)
            self.assertNotIn("new", self.cli.names())
            self.cli.stop("first")
            m = load_manifest(self.state, "first")
            m.update(status="stopped", stopped_at=colab_pool.utc_now_iso())
            colab_pool.save_manifest(self.state, "first", m)

        with mock.patch("time.sleep", side_effect=finish_first) as sleep:
            manifest, _ = self._submit("second", "--no-pool", "--wait-timeout", "3")
        sleep.assert_called_once()
        self.assertEqual(manifest["session"], "second")
        self.assertEqual(self.cli.alive, {"pool-1", "second"})
        self.assertEqual(self.cli.names().count("new"), 1)


class RuntimeAdmissionTests(PoolCase):
    def _clock(self):
        self.elapsed = 0
        self.delays = []

        def advance(delay):
            self.assertGreater(delay, 0)
            self.elapsed += delay
            self.delays.append(delay)

        self.enterContext(mock.patch("time.monotonic", side_effect=lambda: self.elapsed))
        self.enterContext(mock.patch("time.sleep", side_effect=advance))
        self.jitter = self.enterContext(mock.patch("random.uniform", return_value=1.0))

    def test_limit_counts_local_runtimes_once_and_ignores_closed_jobs(self):
        path = self.base / "colab.toml"
        self.assertEqual(ColabConfig.load(path).max_runtimes, 2)
        path.write_text("[budget]\nmax_runtimes = 4\n")
        self.assertEqual(ColabConfig.load(path).max_runtimes, 4)
        for job, extra in (
            ("dedicated", {}), ("launching", {"status": "launching"}),
            ("stopped", {"stopped_at": "yesterday"}), ("done", {"status": "finished"}),
            ("pool-job", {"pool": True}), ("submitted", {"pool_token": "abc"}),
        ):
            colab_pool.save_manifest(self.state, job, {"status": "running", "session": job, **extra})
        state = {"sessions": {s: {"state": s} for s in ("up", "down", "booting", "stopping", "dead")}}
        self.assertEqual(colab_pool._runtime_count(self.cfg, state), 5)
        # A manifest still saying "running" but untouched for hours is a phantom, not a runtime (12 Dec 2026).
        colab_pool.save_manifest(self.state, "phantom", {"status": "running", "session": "phantom"})
        old = time.time() - colab_pool.STALE_MANIFEST_S - 60
        os.utime(self.state / "phantom" / "manifest.json", (old, old))
        self.assertEqual(colab_pool._runtime_count(self.cfg, state), 5)

    def test_inflight_dedicated_reservation_blocks_pool_and_auto_until_manifest_is_published(self):
        self.cfg.max_runtimes = 1
        self._clock()
        with colab_pool.dedicated_runtime(self.cfg, self.cli, "first", "CPU", False, 10):
            # new has succeeded, but the submitter hasn't finished uploading or saved its manifest.
            with self.assertRaisesRegex(ColabError, "max_runtimes=1"):
                pool_up(self.cfg, self.cli, 1, wait_timeout=2)
            with self.assertRaisesRegex(ColabError, "max_runtimes=1"):
                self._job(self.lean, ["lake", "build"], job_id="auto", gpu="T4", wait_timeout=3)
            colab_pool.save_manifest(self.state, "first", {"session": "first", "status": "running"})
        self.assertEqual(self.elapsed, 5)
        self.assertFalse(colab_pool._live_tickets(self.state / "pool/allocating"))
        self.assertEqual(colab_pool._runtime_count(self.cfg, load_state(self.cfg)), 1)
        self.assertEqual(self.cli.alive, {"first"})

    def test_refusals_back_off_with_jitter_and_release_the_reservation(self):
        self._clock()
        create = self.cli.new_session
        attempts = []

        def new(*args, **kwargs):
            attempts.append((self.elapsed, kwargs["timeout"]))
            if len(attempts) == 1:
                return CmdResult(1, "Allocation refused (precondition failed)", "")
            if len(attempts) == 2:
                return CmdResult(1, "", "FAILED_PRECONDITION")
            return create(*args, **kwargs)

        with mock.patch.object(self.cli, "new_session", new):
            with colab_pool.dedicated_runtime(self.cfg, self.cli, "ok", "CPU", False, 9):
                self.assertEqual(self.cli.alive, {"ok"})
        self.assertEqual(attempts, [(0, 9), (2, 7), (6, 3)])
        self.assertEqual(self.jitter.call_count, 2)
        self.assertEqual(self.delays, [2, 4])
        self.assertFalse(colab_pool._live_tickets(self.state / "pool/allocating"))
        with mock.patch.object(self.cli, "new_session", return_value=CmdResult(1, "", "unauthorized")) as new:
            with self.assertRaisesRegex(ColabError, "unauthorized"):
                with colab_pool.dedicated_runtime(self.cfg, self.cli, "bad", "CPU", False, 9):
                    self.fail("unexpected allocation")
            new.assert_called_once()
        self.assertEqual(self.delays, [2, 4])

    def test_queue_and_manual_up_retry_refusals_only_until_the_deadline(self):
        self._clock()
        attempts = []

        def refuse(session, **kwargs):
            attempts.append((session, self.elapsed))
            return CmdResult(1, "", "Allocation refused (precondition failed): too many active sessions")

        with mock.patch.object(self.cli, "new_session", refuse):
            for run in (lambda: colab_pool.wait_for_pool(self.cfg, self.cli, 8),
                        lambda: pool_up(self.cfg, self.cli, 1, wait_timeout=8)):
                attempts.clear()
                start = self.elapsed
                with self.assertRaisesRegex(ColabError, "allocation refused.*max_runtimes=2"):
                    run()
                self.assertEqual(attempts, [("pool-1", start + t) for t in (0, 2, 6)])
                self.assertEqual(self.elapsed - start, 8)
                self.assertFalse(colab_pool._queued(self.cfg))
                self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "down")

    def test_a_released_slot_can_be_claimed_during_growth_backoff(self):
        self._up(size=1)
        busy = claim_session(self.cfg)
        self._clock()
        with (mock.patch.object(self.cli, "new_session", return_value=CmdResult(1, "", "allocation refused")) as new,
              mock.patch.object(colab_pool._AdmissionWait, "pause", side_effect=lambda **kw: release(busy))):
            claim = colab_pool.wait_for_pool(self.cfg, self.cli, 5)
        self.assertEqual(claim.session_id, "pool-1")
        self.assertEqual(new.call_count, 1)
        self.assertEqual(new.call_args.args[0], "pool-2")
        release(claim)

    def test_four_processes_serve_in_arrival_order_after_a_crashed_waiter(self):
        self._up(size=1)
        self.cfg.max_runtimes = 1
        busy = claim_session(self.cfg)
        script = """
import os, sys
from pathlib import Path
from fleet import colab_pool as pool
cfg = pool.ColabConfig(state_dir=Path(sys.argv[1]), max_runtimes=1)
if sys.argv[2] == "crash":
    pool._AdmissionWait.pause = lambda *args, **kwargs: os._exit(17)
claim = pool.wait_for_pool(cfg, None, 15)
try:
    with (cfg.state_dir / "served").open("a") as f:
        print(sys.argv[2], claim.session_id, file=f)
finally:
    pool.release(claim)
"""
        def start(name):
            return subprocess.Popen([sys.executable, "-c", script, str(self.state), name],
                                    cwd=Path(__file__).resolve().parents[1])

        with start("crash") as crashed:
            self.assertEqual(crashed.wait(timeout=5), 17)
        self.assertEqual(len(list((self.state / "pool/queue").iterdir())), 1)
        workers = []
        try:
            for n in range(4):
                workers.append(start(str(n)))
                deadline = time.monotonic() + 5
                while len(colab_pool._queued(self.cfg)) < n + 1:
                    self.assertIsNone(workers[-1].poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            payload = pool_status(self.cfg, check=False)
            self.assertEqual((payload["queued"], payload["desired"]), (4, 1))
            self.assertIn("4 queued", format_pool_status(payload))
            release(busy)
            self.assertIsNone(claim_session(self.cfg), "an opportunistic claim must not jump the queue")
            for worker in workers:
                self.assertEqual(worker.wait(timeout=16), 0)
            self.assertEqual((self.state / "served").read_text().splitlines(), [f"{n} pool-1" for n in range(4)])
            self.assertEqual(list((self.state / "pool/queue").iterdir()), [])
        finally:
            release(busy)
            for worker in workers:
                if worker.poll() is None:
                    worker.terminate()
                worker.wait(timeout=5)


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


class PoolReportTests(PoolCase):
    NOW = dt.datetime(2026, 12, 12, 6, tzinfo=dt.timezone.utc)

    def _log(self, name, *rows):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows) + '{"interrupted":')

    def _report(self, *args):
        out = io.StringIO()
        with (mock.patch("fleet.colab.ColabConfig.load", return_value=self.cfg),
              mock.patch("fleet.colab.ColabCLI", side_effect=AssertionError("report must be offline")),
              mock.patch.object(colab_pool, "_utcnow", return_value=self.NOW),
              mock.patch("sys.stdout", out)):
            self.assertEqual(colab_main(["pool", "report", *args]), 0)
        return out.getvalue()

    def test_report_clips_at_midnight_and_counts_charges_and_boots_once(self):
        def event(at, kind, **fields):
            return dict(at="2026-12-" + at + ":00Z", event=kind, pool=True, session="pool-1", **fields)

        self._log("ledger.jsonl",
                  event("10T22:00", "pool_end", uptime_s=7200, cu_spent=100),
                  event("11T23:30", "pool_heartbeat", uptime_s=1800, cu_spent=0.5),
                  event("11T23:45", "start", job="auto"),
                  event("12T00:15", "pool_job", job="auto", uptime_s=4500, cu_spent=0.4),
                  event("12T00:15", "run_end", job="auto", cu_spent=0.4),
                  event("12T01:00", "pool_end", uptime_s=7200, cu_spent=0.6),
                  event("12T03:00", "pool_end", uptime_s=3600, cu_spent=1),
                  dict(event("12T03:15", "start", job="submit"), session="pool-2"),
                  dict(event("12T04:00", "pool_job", job="submit", cu_spent=0.5), session="pool-2"),
                  dict(event("12T04:10", "run_end", job="cold", cu_spent=80), pool=False),
                  event("12T07:00", "pool_end", uptime_s=7200, cu_spent=100))
        self._log("pool/decisions.jsonl",
                  dict(at="2026-12-12T02:00:00Z", action="up", session="pool-1"),
                  dict(at="2026-12-12T03:00:00Z", action="down", session="pool-1"))
        save_state(self.cfg, {"sessions": {"pool-2": {
            "state": "up", "created_at": "2026-12-12T03:00:00Z", "last_heartbeat_at": "2026-12-12T04:00:00Z",
        }}})
        _write(self.state, "submit/manifest.json", json.dumps({
            "pool": True, "job_id": "submit", "status": "finished", "cu_spent": 0.5,
            "created_at": "2026-12-12T03:05:00Z", "pool_released_at": "2026-12-12T04:00:00Z",
            "pool_finished_epoch": int(self.NOW.replace(hour=3, minute=45).timestamp()),
        }))
        self._log("pool/events.jsonl", *[
            dict(at=f"2026-12-12T0{i}:01:00Z", event="fallback", command="auto", reason=r)
            for i, r in enumerate(["GPU requested", "no free pool session", "no free pool session"])
        ])

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.state.rglob("*") if p.is_file()}

        before = snapshot()
        payload = json.loads(self._report("--days", "2", "--json"))
        first, second = payload["days"]
        self.assertEqual((first["day"], first["pool_hours"], first["busy_minutes"]), ("2026-12-11", 1, 15))
        self.assertEqual((second["pool_hours"], second["busy_minutes"], second["jobs"]), (3, 45, 2))
        self.assertEqual((first["cu_spent"], second["cu_spent"]), (0.5, 2.5))
        self.assertIsNone(first["fallbacks"])
        self.assertIn("pool/events.jsonl", str(first["missing"]))
        total = payload["total"]
        self.assertEqual((total["pool_hours"], total["busy_minutes"], total["utilisation_pct"]), (4, 60, 25))
        self.assertEqual((total["cu_spent"], total["cu_per_hour"], total["cu_per_job"]), (3, 0.75, 1.5))
        self.assertEqual((total["fallbacks"], total["top_reason"]), (3, "no free pool session"))
        text = self._report("--days", "2").splitlines()
        self.assertEqual(len(text), 4)
        self.assertEqual(len({line.index(" CU/job") for line in text[:-1]}), 1)
        self.assertTrue(text[2].startswith("total"))
        self.assertTrue(text[2].endswith("3 fresh (no free pool session)"))
        self.assertEqual(text[-1], "served 2 jobs / 4.00 pool-h; 0.75 CU per pool-hour; 1.50 CU per served job")
        self.assertEqual(snapshot(), before)
        today = json.loads(self._report("--days", "1", "--json"))["total"]
        self.assertEqual((today["pool_hours"], today["busy_minutes"], today["cu_spent"]), (3, 45, 2.5))

    def test_missing_history_is_not_zero_or_account_wide_spend(self):
        self.assertFalse(self.state.exists())
        lines = self._report().splitlines()
        self.assertEqual(len(lines), 9)
        self.assertIn("- CU/job", lines[0])
        self.assertFalse(self.state.exists())
        self._log("balance.jsonl", dict(at="2026-12-12T00:00:00Z", balance_cu=99),
                  dict(at="2026-12-12T01:00:00Z", balance_cu=88))
        self._log("ledger.jsonl", dict(at="2026-12-12T01:00:00Z", pool=True, event="pool_job", job="lost"))
        total = json.loads(self._report("--json"))["total"]
        self.assertEqual(total["jobs"], 1)
        for key in ("busy_minutes", "utilisation_pct", "pool_hours", "cu_spent", "cu_per_job", "fallbacks"):
            self.assertIsNone(total[key], key)
        for record in ("created_at", "uptime_s", "cu_spent", "events.jsonl"):
            self.assertIn(record, str(total["missing"]))
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            self._report("--days", "0")

    def test_manifest_and_sample_only_and_no_fallback_since_tracking(self):
        self._log("pool/events.jsonl", dict(event="tracking", at="2026-12-11T01:00:00Z"))
        _write(self.state, "pool/today.json", json.dumps({"day": "2026-12-12", "on_s": 7200, "idle_s": 0}))
        _write(self.state, "job/manifest.json", json.dumps({
            "job_id": "job", "pool": True, "status": "failed", "cu_spent": 0.25,
            "created_at": "2026-12-12T03:00:00Z", "updated_at": "2026-12-12T03:30:00Z",
        }))
        total = json.loads(self._report("--json"))["total"]
        self.assertEqual((total["pool_hours"], total["jobs"], total["busy_minutes"]), (2, 1, 30))
        self.assertEqual((total["utilisation_pct"], total["fallbacks"]), (25, 0))
        self.assertIsNone(total["top_reason"])

    def test_unclosed_start_has_no_invented_finish_and_stale_heartbeat_stops_at_observation(self):
        self._log("ledger.jsonl",
                  dict(event="pool_heartbeat", pool=True, session="pool-1", uptime_s=3600,
                       at="2026-12-12T01:00:00Z", cu_spent=0.7),
                  dict(event="start", pool=True, session="pool-1", job="abandoned", at="2026-12-12T01:01:00Z"))
        save_state(self.cfg, {"sessions": {"pool-1": {
            "state": "up", "created_at": "2026-12-12T00:00:00Z", "last_heartbeat_at": "2026-12-12T01:10:00Z",
        }}})
        total = json.loads(self._report("--json"))["total"]
        self.assertEqual((total["jobs"], total["busy_minutes"], total["unclosed_jobs"]), (0, 0, 1))
        self.assertAlmostEqual(total["pool_hours"], 70 / 60, places=4)
        self.assertIsNone(total["cu_per_job"])
        self.assertIn("pool_job", str(total["missing"]))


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
        for template in (POOL_CACHE_RESTORE, POOL_CACHE_BUILD, POOL_APPLY_AND_LAUNCH, POOL_BUILD_ARCHIVE, POOL_BUILD_RESTORE):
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

    def test_transfers_recover_after_two_lost_connections(self):
        for verb in ("upload", "download"):
            with self.subTest(verb=verb):
                cli = self.cli()
                cli.run = mock.Mock(side_effect=[
                    CmdResult(1, "", "RuntimeError: Connection was lost."),
                    CmdResult(1, "", "RuntimeError: Connection was lost."),
                    CmdResult(0, "ok", ""),
                ])
                cli.exec_code = mock.Mock(return_value=CmdResult(0, "", ""))
                remote = "/content/pool/job.tar.gz"
                paths = ("job.tar.gz", remote) if verb == "upload" else (remote, "job.tar.gz")
                result = getattr(cli, verb)("pool-1", *paths)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(cli.delays, [5, 15])
                self.assertEqual([c.args for c in cli.run.call_args_list], [(verb, "-s", "pool-1", *paths)] * 3)

    def test_transfer_retries_share_one_timeout(self):
        for verb in ("upload", "download"):
            with self.subTest(verb=verb):
                self._check_transfer_timeout(verb)

    def _check_transfer_timeout(self, verb):
        cli = self.cli()
        elapsed = 0
        attempts = []

        def run(*args, timeout):
            nonlocal elapsed
            attempts.append(timeout)
            elapsed += 3
            return CmdResult(1, "", "502 Server Error")

        def sleep(delay):
            nonlocal elapsed
            elapsed += delay

        cli.run = run
        cli.transport_sleeper = sleep
        with mock.patch("time.monotonic", side_effect=lambda: elapsed):
            remote, local = "/content/out.tar.gz", "/tmp/out.tar.gz"
            paths = (local, remote) if verb == "upload" else (remote, local)
            result = getattr(cli, verb)("pool-1", *paths, timeout=12)
        self.assertTrue(result.timed_out)
        self.assertEqual(attempts, [12, 4])
        self.assertEqual(elapsed, 12)

    def test_retry_window_bounds_slow_transfer_attempts(self):
        cli = self.cli()
        elapsed = 0
        timeouts = []

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def run(*args, timeout):
            timeouts.append(timeout)
            advance(min(timeout, 30))
            return CmdResult(1, "", "RuntimeError: Connection was lost.")

        cli.run = run
        cli.transport_sleeper = advance
        with mock.patch("time.monotonic", side_effect=lambda: elapsed):
            result = cli.upload("pool-1", "job.tar.gz", "/content/job.tar.gz", timeout=900)
        self.assertTrue(result.timed_out)
        self.assertEqual(timeouts, [900, 85, 40])
        self.assertEqual(elapsed, 30 + 90)

    def test_a_mount_that_keeps_failing_says_why_without_the_token(self) -> None:
        cli = self.cli()
        cli.run = lambda *args, timeout=None: CmdResult(
            1, "", f"RuntimeError: Connection was lost: {self.TOKEN_URL}",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ColabConfig(state_dir=Path(tmp))
            rec, notes = {"id": "pool-1", "cache": {}}, []
            _provision(cfg, cli, rec, notes)
        message = " ".join(notes)
        self.assertFalse(rec["drive"])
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
        start = src.index("def _lake_cache_bytes")
        ns: dict = {"os": os, "shutil": __import__("shutil"), "sys": sys}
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

    def test_supervisor_trims_oversize_lake_cache_before_job(self) -> None:
        from fleet.colab_auto import REMOTE_AUTO_SUPERVISOR_SRC

        start = REMOTE_AUTO_SUPERVISOR_SRC.index("def _lake_cache_bytes")
        ns: dict = {"os": os, "shutil": __import__("shutil"), "sys": sys}
        exec(REMOTE_AUTO_SUPERVISOR_SRC[start:REMOTE_AUTO_SUPERVISOR_SRC.index("\nrc = 0", start)], ns)
        with tempfile.TemporaryDirectory() as cache_dir:
            Path(cache_dir, "blob").write_bytes(b"x" * 20)
            env = {"LAKE_ARTIFACT_CACHE": "true", "LAKE_CACHE_DIR": cache_dir}
            ns["_enforce_lake_artifact_cache"](env, {"lake_cache_max_bytes": 10})
            self.assertFalse(Path(cache_dir).exists())
            self.assertEqual(env["LAKE_ARTIFACT_CACHE"], "true")


class PoolScheduleTests(PoolCase):
    """Demand tick, build-tree cache, and a background warm-up. No real Colab calls."""

    NOW = dt.datetime(2026, 12, 11, 6, 30, tzinfo=dt.timezone.utc)  # Friday 06:30Z

    def setUp(self) -> None:
        super().setUp()
        # Complete the detached worker deterministically against the in-memory Colab CLI.
        self.launcher = self.enterContext(mock.patch.object(
            colab_pool, "_launch_provision",
            side_effect=lambda cfg, cli, rec, fd: colab_pool._provision_boot(cfg, cli, dict(rec)),
        ))

    def _pace(self, name: str):
        return mock.patch("fleet.colab_pool.compute_pace", return_value=mock.Mock(state=name))

    def _tick(self, pace: str = "PUSH", **kw) -> dict:
        with self._pace(pace):
            return pool_tick(self.cfg, self.cli, now=kw.pop("now", self.NOW), **kw)

    def _rows(self, *rows: dict) -> list[dict]:
        return list(rows)

    def _route(self, *, minutes_ago: float = 5, now: dt.datetime | None = None, **extra: object) -> dict:
        moment = (now or self.NOW) - dt.timedelta(minutes=minutes_ago)
        row = {
            "at": moment.isoformat(timespec="seconds"),
            "target": "colab",
            "auto_eligible": True,
            "label": "proofs",
            "reason": "warm",
        }
        row.update(extra)
        return row

    def _backdate(self, session_id: str, minutes: float, now: dt.datetime | None = None) -> None:
        moment = now or self.NOW
        state = load_state(self.cfg)
        when = (moment - dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
        state["sessions"][session_id]["created_at"] = when
        state["sessions"][session_id]["last_job_at"] = when
        save_state(self.cfg, state)

    def _decisions(self) -> list[dict]:
        path = self.state / "pool" / "decisions.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_hung_drive_archives_share_a_deadline_and_the_idle_session_stops(self) -> None:
        self._up(size=1)
        self._backdate("pool-1", 75)
        state = load_state(self.cfg)
        repos = state["sessions"]["pool-1"]["repos"]
        repos["another"] = dict(next(iter(repos.values())))
        save_state(self.cfg, state)
        # Exercise the real outer subprocess timeout. This local CLI ignores --timeout.
        sleeper = self.base / "hung-colab"
        sleeper.write_text("#!/bin/sh\nexec sleep 12\n")
        sleeper.chmod(0o700)
        hung = ColabCLI(str(sleeper))
        with mock.patch.object(colab_pool, "TICK_ARCHIVE_S", 1.5), mock.patch.object(
            self.cli, "exec_code", side_effect=hung.exec_code,
        ) as archive, mock.patch.object(self.cli, "stop", wraps=self.cli.stop) as stop:
            start = time.monotonic()
            self._tick(routing_rows=[])
            elapsed = time.monotonic() - start
        self.assertEqual(archive.call_count, 1)
        self.assertGreater(archive.call_args.kwargs["hard_timeout"], 0)
        self.assertLessEqual(archive.call_args.kwargs["hard_timeout"], 1.5)
        stop.assert_called_once_with("pool-1", timeout=colab_pool.STOP_S)
        self.assertLess(elapsed, 4)
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "down")

    def test_overlap_skips_before_probes_and_an_abandoned_tick_lock_is_reusable(self) -> None:
        lock_path = self.state / "pool" / "tick.lock"
        lock_path.parent.mkdir(parents=True)
        with lock_path.open("w") as owner:
            owner.write("stale pid")
            fcntl.flock(owner, fcntl.LOCK_EX)
            skipped = self._tick(routing_rows=[self._route()])
            self.assertIn("skipped", colab_pool.format_pool_tick(skipped))
            self.assertEqual(self.cli.calls, [])
        self._tick(routing_rows=[self._route()])
        self.assertEqual(self.cli.alive, {"pool-1"})

    def test_long_boot_survives_ticks_and_recycle_waits_for_a_ready_replacement(self) -> None:
        self.enterContext(mock.patch.object(colab_pool, "_utcnow", return_value=self.NOW))
        self._up(size=1)
        self._backdate("pool-1", self.cfg.pool_max_age_min - 10)
        worker = {}
        def hold_lease(cfg, cli, rec, fd):
            worker.update(fd=os.dup(fd), rec=dict(rec))

        self.launcher.side_effect = hold_lease
        self._tick(routing_rows=[self._route()])
        try:
            self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})
            self._backdate("pool-2", 50)
            self._tick(routing_rows=[self._route()])
            self.assertEqual(self.cli.stopped, [])
            self.assertEqual(self.launcher.call_count, 1)
            self.assertEqual(load_state(self.cfg)["sessions"]["pool-2"]["state"], "booting")
            colab_pool._provision_boot(self.cfg, self.cli, worker["rec"])
        finally:
            os.close(worker["fd"])
        self._tick(routing_rows=[self._route()])
        self.assertEqual(self.cli.alive, {"pool-2"})
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-2"]["state"], "up")

    def test_detached_cold_build_keeps_its_lease_after_tick_returns(self) -> None:
        # Run the real worker with a local Colab executable. Hold its first cache build
        # until the second tick has observed it and returned.
        marker = self.base / "building"
        release_build = self.base / "release"
        backend = self.base / "fake-colab"
        backend.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys, time\n"
            "if '-f' in sys.argv:\n"
            "    code = pathlib.Path(sys.argv[sys.argv.index('-f') + 1]).read_text()\n"
            "    if '__POOL_CACHE__' in code: print('__POOL_CACHE__ exists=false')\n"
            "    if '[pool-cache]' in code:\n"
            f"        pathlib.Path({str(marker)!r}).write_text(sys.argv[-1])\n"
            "        end = time.monotonic() + 15\n"
            f"        while not pathlib.Path({str(release_build)!r}).exists() and time.monotonic() < end:\n"
            "            time.sleep(0.02)\n"
        )
        backend.chmod(0o700)
        self.cli.colab_bin = str(backend)
        workers = []
        def launch(*args):
            workers.append(_launch_provision(*args))

        self.launcher.side_effect = launch
        try:
            self._tick(routing_rows=[self._route()])
            self.assertEqual(len(workers), 1)
            worker = workers[0]
            deadline = time.monotonic() + 8
            while not marker.exists() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.is_file(), "worker did not reach the first cache build")
            self.assertGreaterEqual(int(marker.read_text()), 50 * 60)
            self._tick(routing_rows=[self._route(), self._route(label="second")])
            self.assertEqual(self.cli.alive, {"pool-1"})
            self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "booting")
        finally:
            release_build.touch()
            for worker in workers:
                self.assertEqual(worker.wait(timeout=10), 0)
        self._tick(routing_rows=[self._route()])
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up")
        self.assertEqual(self.launcher.call_count, 1)

    def test_timed_out_stop_is_unavailable_and_retried_without_archiving_again(self) -> None:
        self._up(size=1)
        self._backdate("pool-1", 75)
        with mock.patch.object(self.cli, "stop", return_value=CmdResult(124, "", "", timed_out=True)) as stop:
            self._tick(routing_rows=[])
            stop.assert_called_once_with("pool-1", timeout=colab_pool.STOP_S)
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "stopping")
        self.assertIsNone(free_session(self.cfg))
        with mock.patch.object(self.cli, "exec_code", wraps=self.cli.exec_code) as archive:
            self._tick(routing_rows=[])
            archive.assert_not_called()
        self.assertFalse(self.cli.alive)
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "down")

    def test_an_existing_job_preserves_a_session_reserved_by_a_later_tick(self) -> None:
        self._up(size=1)
        claim = claim_session(self.cfg)
        self.assertIsNotNone(claim)
        try:
            self._tick(routing_rows=[self._route(), self._route(label="another")])
            claim.rec["jobs"] = 1
            claim.save(self.cfg)
        finally:
            release(claim)
        sessions = load_state(self.cfg)["sessions"]
        self.assertEqual(sessions["pool-1"]["jobs"], 1)
        self.assertEqual(sessions["pool-2"]["state"], "up")

    def test_pool_down_during_runtime_creation_cleans_up_the_late_session(self) -> None:
        create = self.cli.new_session
        def late(*args, **kwargs):
            pool_down(self.cfg, self.cli)
            return create(*args, **kwargs)

        with mock.patch.object(self.cli, "new_session", side_effect=late):
            self._tick(routing_rows=[self._route()])
        self.launcher.assert_not_called()
        self.assertFalse(self.cli.alive)
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "down")

    def test_deadline_after_cli_saved_ready_session_continues_provisioning(self):
        create = self.cli.new_session

        def late(session, **kwargs):
            create(session, **kwargs)
            return CmdResult(124, f"[colab] Creating session '{session}'...\n[colab] Session READY.\n",
                             "", timed_out=True)

        with mock.patch.object(self.cli, "new_session", side_effect=late):
            self._tick(routing_rows=[self._route()])
            self._tick(routing_rows=[self._route()])
        self.assertEqual(self.cli.names().count("new"), 1)
        self.launcher.assert_called_once()
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up")
        self.assertFalse(self.cli.stopped)

    def test_failed_boot_shows_one_aged_line_until_next_tick(self):
        failed = CmdResult(1, "[colab] Creating session 'pool-1'...\n", "out of quota\ntry later")
        with (mock.patch.object(self.cli, "new_session", return_value=failed),
              mock.patch.object(colab_pool, "utc_now_iso", return_value=self.NOW.isoformat())):
            self._tick(routing_rows=[self._route()])
        later = self.NOW + dt.timedelta(minutes=5)
        payload = pool_status(self.cfg, check=False, now=later)
        row = payload["sessions"][0]
        self.assertEqual((row["state"], row["error_age_min"]), ("down", 5))
        self.assertNotIn("\n", row["note"])
        self.assertRegex(format_pool_status(payload), r"pool-1 +down +error 5m ago .*out of quota try later")
        self._tick(now=later, routing_rows=[])
        self.assertFalse(load_state(self.cfg)["sessions"]["pool-1"].get("note"))
        self.launcher.assert_not_called()

    def test_nonzero_exit_after_ready_needs_a_live_runtime(self):
        ready = CmdResult(1, "[colab] Session READY.\n", "cleanup failed")
        with mock.patch.object(self.cli, "new_session", return_value=ready):
            self._tick(routing_rows=[self._route()])
            self.launcher.assert_not_called()
            self.cli.alive.add("pool-1")
            self._tick(routing_rows=[self._route()])
        self.launcher.assert_called_once()
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up")

    def test_old_multiline_error_expires_without_a_tick_and_normal_down_note_survives(self):
        old = (self.NOW - dt.timedelta(hours=13)).isoformat()
        save_state(self.cfg, {"sessions": {
            "pool-1": {"state": "down", "created_at": old, "note": "pool down"},
            "pool-2": {"state": "down", "created_at": old,
                       "note": "could not provision a runtime: [colab] Creating session 'pool-2'...\n[colab] Session READY."},
        }})
        payload = pool_status(self.cfg, check=False, now=self.NOW)
        self.assertEqual([r["note"] for r in payload["sessions"]], ["pool down", ""])
        self.assertNotIn("READY", format_pool_status(payload))
        self._tick(routing_rows=[])
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["note"], "pool down")
        self.assertFalse(load_state(self.cfg)["sessions"]["pool-2"].get("note"))

    def test_timeout_without_final_ready_still_fences_the_slot(self):
        failed = CmdResult(124, "[colab] Session READY.\ncreation failed", "", timed_out=True)
        with mock.patch.object(self.cli, "new_session", return_value=failed):
            self._tick(routing_rows=[self._route()])
        rec = load_state(self.cfg)["sessions"]["pool-1"]
        self.assertEqual(rec["state"], "stopping")
        self.assertIn("timed out", rec["note"])
        self.launcher.assert_not_called()

    def test_an_interrupted_boot_stops_and_discards_a_previous_boot_result(self) -> None:
        self._up(size=1)
        pool_down(self.cfg, self.cli)
        self.launcher.side_effect = lambda *args: None  # Worker exits without publishing.
        self._tick(routing_rows=[self._route()])
        self.assertFalse(self.cli.alive)
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "down")

    def test_tick_holds_when_nothing_wants_a_session_and_is_idempotent(self) -> None:
        first = self._tick(routing_rows=[], jobs=[])
        second = self._tick(routing_rows=[], jobs=[])
        self.assertEqual(first["want"], 0)
        self.assertEqual(self.cli.alive, set())
        self.assertEqual(self._decisions(), [])
        self.assertEqual(second["actions"], [])
        self.assertEqual(len(self._decisions()), 0)

    def test_a_recent_colab_route_starts_one_cpu_session_and_a_second_tick_does_not(self) -> None:
        payload = self._tick(routing_rows=[self._route()])
        self.assertEqual(self.cli.alive, {"pool-1"})
        self.assertEqual(payload["actions"][0]["action"], "up")
        self.assertIn("routing", payload["actions"][0]["reason"])
        self.assertTrue(all(call[2] == "CPU" for call in self.cli.calls if call[0] == "new"))
        again = self._tick(routing_rows=[self._route()])
        self.assertEqual(again["actions"], [])
        self.assertEqual(len(self._decisions()), 1)
        self.assertEqual(self.cli.alive, {"pool-1"})

    def test_spare_session_is_kept_free_while_the_credit_pace_says_push(self):
        import dataclasses
        self.cfg = dataclasses.replace(self.cfg, pool_spare_when_push=True)
        self._up(size=1)
        self._backdate("pool-1", 5)
        claim_session(self.cfg, now=self.NOW)
        self.assertEqual(self._tick(pace="OK", routing_rows=[], jobs=[])["want"], 1)
        self.assertEqual(self._tick(pace="PUSH", routing_rows=[], jobs=[])["want"], 2)
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})

    def test_queue_is_demand_even_without_routes_and_shrinks_only_after_idle(self):
        self._up(size=1)
        self._backdate("pool-1", 5)
        busy = claim_session(self.cfg, now=self.NOW)
        ticket = colab_pool._ticket(self.state / "pool/queue")
        status = pool_status(self.cfg, check=False, now=self.NOW)
        self.assertEqual((status["queued"], status["desired"]), (1, 2))
        first = self._tick(routing_rows=[], jobs=[])
        self.assertEqual((first["queued"], first["pressure"], first["want"]), (1, 2, 2))
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})
        ticket.unlink()
        self.assertEqual(self._tick(routing_rows=[], jobs=[])["want"], 1)
        self.assertEqual(len(self.cli.alive), 2)
        self._backdate("pool-2", 61)
        self._tick(routing_rows=[], jobs=[])
        self.assertEqual(self.cli.alive, {"pool-1"})
        self.assertEqual(load_state(self.cfg)["desired"], 1)
        release(busy)

    def test_tick_defers_growth_while_dedicated_and_warm_sessions_fill_account(self):
        self._up(size=1)
        self._backdate("pool-1", 5)
        colab_pool.save_manifest(self.state, "other", {"job_id": "other", "session": "other", "status": "running"})
        routes = [self._route(), self._route(label="second")]
        self.cli.calls.clear()
        tick = self._tick(routing_rows=routes)
        self.assertEqual(tick["want"], 2)
        self.assertNotIn("new", self.cli.names())
        self.assertIn("max_runtimes=2", " ".join(tick["notes"]))
        colab_pool.save_manifest(self.state, "other", {"session": "other", "status": "stopped"})
        self._tick(routing_rows=routes)
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})

    def test_two_eligible_jobs_allow_a_second_session(self) -> None:
        self._tick(routing_rows=[self._route(minutes_ago=4, label="proofs"), self._route(minutes_ago=2, label="other")])
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})
        self.assertTrue(all(call[2] == "CPU" for call in self.cli.calls if call[0] == "new"))
        self.assertLessEqual(len(self.cli.alive), self.cfg.pool_max_size)

    def test_health_and_medical_routes_are_not_demand(self) -> None:
        self._tick(
            routing_rows=[
                self._route(label="patient-notes", cwd="/work/medical/study", reason="matched health"),
            ]
        )
        self.assertEqual(self.cli.alive, set())
        self.assertEqual(self._decisions(), [])

    def test_idle_stop_follows_pace_unless_this_hour_or_the_next_is_busy(self) -> None:
        def quiet(pace: str, idle_min: float) -> str:
            self.cli.alive.clear()
            self.cli.stopped.clear()
            self._up(size=1)
            self._backdate("pool-1", idle_min)
            self._tick(pace=pace, routing_rows=[], jobs=[])
            return load_state(self.cfg)["sessions"]["pool-1"]["state"]

        self.assertEqual(quiet("PUSH", 50), "up")
        self.assertEqual(quiet("PUSH", 70), "down")
        self.assertEqual(quiet("ON PACE", 20), "up")
        self.assertEqual(quiet("ON PACE", 40), "down")
        self.assertEqual(quiet("EASE", 10), "up")
        self.assertEqual(quiet("EASE", 16), "down")
        reasons = [row["reason"] for row in self._decisions() if row["action"] == "down"]
        self.assertTrue(reasons)
        self.assertTrue(all("hour quiet" in reason for reason in reasons))

    def test_a_busy_hour_keeps_an_idle_session(self) -> None:
        now = dt.datetime(2026, 12, 11, 6, 50, tzinfo=dt.timezone.utc)
        self._up(size=1)
        self._backdate("pool-1", 90, now)
        both = [
            self._route(minutes_ago=40, now=now),
            {
                "at": (now - dt.timedelta(days=7)).isoformat(timespec="seconds"),
                "target": "colab",
                "auto_eligible": True,
                "label": "proofs",
            },
        ]
        # 06:10Z this Friday and 06:50Z last Friday: the hour is busy, and neither row is demand-now.
        payload = self._tick(now=now, routing_rows=both, jobs=[])
        self.assertFalse(payload["demand_now"])
        self.assertTrue(payload["busy_now"])
        self.assertIn("Fri 06", payload["busy_line"])
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up")
        self.assertFalse(any(row["action"] == "down" for row in self._decisions()))

    def test_a_busy_hour_within_ten_minutes_starts_a_session(self) -> None:
        soon = dt.datetime(2026, 12, 11, 6, 51, tzinfo=dt.timezone.utc)
        # Friday 07Z cannot be "this week" yet (it is nine minutes away), so the two
        # occurrences are the previous Friday and the Friday before that.
        rows = []
        for moment in (
            soon - dt.timedelta(days=7) + dt.timedelta(minutes=19),
            soon - dt.timedelta(days=14) + dt.timedelta(minutes=19),
        ):
            rows.append(
                {
                    "at": moment.isoformat(timespec="seconds"),
                    "target": "colab",
                    "auto_eligible": True,
                    "label": "proofs",
                }
            )
        payload = self._tick(now=soon, routing_rows=rows, jobs=[])
        self.assertTrue(payload["busy_soon"])
        self.assertEqual(self.cli.alive, {"pool-1"})
        self.assertTrue(any(call[2] == "CPU" for call in self.cli.calls if call[0] == "new"))

    def test_the_next_busy_hour_is_not_stopped_even_when_it_is_more_than_ten_minutes_away(self) -> None:
        self._up(size=1)
        self._backdate("pool-1", 90)
        rows = []
        for moment in (
            self.NOW - dt.timedelta(days=7) + dt.timedelta(minutes=30),
            self.NOW - dt.timedelta(days=14) + dt.timedelta(minutes=30),
        ):
            rows.append(
                {
                    "at": moment.isoformat(timespec="seconds"),
                    "target": "colab",
                    "auto_eligible": True,
                    "label": "proofs",
                }
            )
        payload = self._tick(routing_rows=rows, jobs=[])
        self.assertTrue(payload["busy_next"])
        self.assertFalse(payload["busy_soon"])
        self.assertEqual(load_state(self.cfg)["sessions"]["pool-1"]["state"], "up")

    def test_one_week_of_work_does_not_mark_the_hour_busy(self) -> None:
        payload = self._tick(routing_rows=[self._route()], jobs=[])
        profile = json.loads((self.state / "pool" / "profile.json").read_text())
        self.assertEqual(profile["busy"], [])
        self.assertIn("both of the last 2 weeks", profile["rule"])
        self.assertEqual(payload["busy_line"], "—")

    def test_full_heavy_slots_with_a_queue_are_demand_and_a_health_queue_is_not(self) -> None:
        status = "slot 1: proofs · pid 1 · lake build\nslot 2: other · pid 2 · cargo test\nslot 3: off (limit 2)\n"
        jobs = [
            {
                "start": (self.NOW - dt.timedelta(minutes=5)).timestamp(),
                "end": self.NOW.timestamp(),
                "waited": 12,
                "cmd": "lake build",
                "label": "proofs",
            }
        ]
        self._tick(routing_rows=[], jobs=jobs, heavy_status=status)
        self.assertEqual(self.cli.alive, {"pool-1"})
        pool_down(self.cfg, self.cli)
        health = [
            {
                "start": (self.NOW - dt.timedelta(minutes=5)).timestamp(),
                "waited": 20,
                "cmd": "python train.py",
                "label": "patient-export",
                "cwd": "/work/medical/notes",
            }
        ]
        self._tick(routing_rows=[], jobs=health, heavy_status=status + "heavy-slot: all slots busy; waiting\n")
        self.assertEqual(self.cli.alive, set())

    def test_recycle_starts_the_replacement_before_the_old_session_stops(self) -> None:
        self._up(size=1)
        self._backdate("pool-1", self.cfg.pool_max_age_min - 10)
        before = len(self.cli.calls)
        self._tick(routing_rows=[self._route()])
        calls = self.cli.calls[before:]
        new_at = next(i for i, call in enumerate(calls) if call[0] == "new" and call[1] == "pool-2")
        stop_at = next(i for i, call in enumerate(calls) if call[0] == "stop" and call[1] == "pool-1")
        self.assertLess(new_at, stop_at)
        self.assertEqual(self.cli.alive, {"pool-2"})
        self.assertTrue(any(row["action"] == "recycle" for row in self._decisions()))
        self.assertTrue(all(call[2] == "CPU" for call in self.cli.calls if call[0] == "new"))

    def test_recycle_does_not_exceed_max_size(self) -> None:
        self._up(size=2)
        self._backdate("pool-1", self.cfg.pool_max_age_min - 10)
        self._backdate("pool-2", self.cfg.pool_max_age_min - 10)
        self._tick(routing_rows=[self._route(), self._route(label="other")])
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})
        self.assertFalse(any(call[0] == "new" and call[1] == "pool-3" for call in self.cli.calls))
        self.assertFalse(any(row["action"] == "recycle" for row in self._decisions()))

    def test_status_shows_on_hours_idle_hours_and_the_busy_profile_on_one_line_each(self) -> None:
        self._up(size=1)
        start = dt.datetime(2026, 12, 11, 1, 0, tzinfo=dt.timezone.utc)
        state = load_state(self.cfg)
        state["sessions"]["pool-1"]["created_at"] = start.isoformat(timespec="seconds")
        save_state(self.cfg, state)
        sample_pool_hours(self.cfg, now=start)
        sample_pool_hours(self.cfg, now=start + dt.timedelta(hours=2))
        today = json.loads((self.state / "pool" / "today.json").read_text())
        real_now = dt.datetime.now(dt.timezone.utc)
        today["at"] = real_now.isoformat(timespec="seconds")
        today["day"] = real_now.strftime("%Y-%m-%d")  # status samples at the real clock; keep the same day
        (self.state / "pool" / "today.json").write_text(json.dumps(today))
        (self.state / "pool").mkdir(parents=True, exist_ok=True)
        (self.state / "pool" / "profile.json").write_text(
            json.dumps({"busy": [{"dow": 4, "hour": 6, "label": "Fri 06:00Z"}], "rule": "both weeks"})
        )
        text = format_pool_status(pool_status(self.cfg, None, check=False))
        on = next(line for line in text.splitlines() if line.strip().startswith("on"))
        idle = next(line for line in text.splitlines() if line.strip().startswith("idle"))
        busy = next(line for line in text.splitlines() if line.strip().startswith("busy"))
        self.assertIn("2.0 h", on)
        self.assertIn("today", on)
        self.assertIn("2.0 h", idle)
        self.assertIn("Fri 06", busy)
        self.assertEqual(on.count("\n") + idle.count("\n") + busy.count("\n"), 0)

    def test_archive_script_keeps_two_skips_oversize_and_restores_the_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            build = work / ".lake" / "build"
            build.mkdir(parents=True)
            (build / ".pool-build-key").write_text("abc\n")
            (build / "Main.olean").write_bytes(b"olean")
            (work / "lake-manifest.json").write_text("{}\n")
            (work / ".lake" / "extra.trace").write_text("trace\n")
            folder = root / "drive"
            folder.mkdir()

            def _run(archive: Path, max_bytes: int) -> str:
                code = POOL_BUILD_ARCHIVE.format(
                    cfg_json=json.dumps(
                        {"work_root": str(work), "archive": str(archive), "max_bytes": max_bytes, "key": "abc"}
                    )
                )
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    exec(code, {})
                return buf.getvalue()

            import contextlib

            first = folder / "abc-1.tar.gz"
            out = _run(first, max_bytes=3 * 1024**3)
            self.assertIn("archived=true", out)
            self.assertIn("os.replace", POOL_BUILD_ARCHIVE)
            self.assertFalse(Path(str(first) + ".part").exists())
            os.utime(first, (1, 1))
            second = folder / "abc-2.tar.gz"
            _run(second, max_bytes=3 * 1024**3)
            os.utime(second, (2, 2))
            third = folder / "abc-3.tar.gz"
            _run(third, max_bytes=3 * 1024**3)
            left = sorted(p.name for p in folder.glob("*.tar.gz"))
            self.assertEqual(left, ["abc-2.tar.gz", "abc-3.tar.gz"])

            huge = build / "big.o"
            huge.write_bytes(b"x" * 50)
            skipped = folder / "abc-big.tar.gz"
            out = _run(skipped, max_bytes=10)
            self.assertIn("reason=size", out)
            self.assertFalse(skipped.exists())
            self.assertFalse(Path(str(skipped) + ".part").exists())
            huge.unlink()

            dest = root / "restored"
            code = POOL_BUILD_RESTORE.format(
                cfg_json=json.dumps({"folder": str(folder), "key": "abc", "work_root": str(dest)})
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                exec(code, {})
            self.assertIn("restored=true", buf.getvalue())
            self.assertTrue((dest / ".lake" / "build" / ".pool-build-key").is_file())
            self.assertEqual((dest / "lake-manifest.json").read_text(), "{}\n")
            self.assertEqual((dest / ".lake" / "extra.trace").read_text(), "trace\n")

    def test_a_restored_build_tree_makes_the_next_job_skip_the_rebuild(self) -> None:
        self._up(size=1)
        spec = cache_spec(self.lean)
        root = f"/content/pool/work/{spec['repo_id']}"
        tree = self.cli.trees.setdefault(root, {})
        tree[".lake/build/.pool-build-key"] = (spec["key"] + "\n").encode()
        tree[".lake/build/Main.olean"] = b"olean"
        tree["lake-manifest.json"] = b"{}\n"
        pool_down(self.cfg, self.cli)
        self.assertTrue(self.cli.build_archives, "stopping archives the build tree")
        self.cli.trees.clear()
        self._up(size=1)
        restored = self.cli.trees[root]
        self.assertEqual(restored[".lake/build/.pool-build-key"], (spec["key"] + "\n").encode())
        self.assertTrue(self.cli.build_restored)
        self.cli.build_hits.clear()
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn(root, self.cli.build_hits)

    def test_a_successful_job_archives_at_most_hourly_and_a_stop_still_archives(self) -> None:
        self._up(size=1)
        spec = cache_spec(self.lean)
        self.cli.job_writes = {".lake/build/.pool-build-key": b"k\n", ".lake/build/a.o": b"abc"}
        self._job(self.lean, ["lake", "build"])
        self.assertEqual(len(self.cli.build_archives), 1)
        self._job(self.lean, ["lake", "build"])
        self.assertEqual(len(self.cli.build_archives), 1, "a second job inside the hour does not write again")
        state = load_state(self.cfg)
        state["sessions"]["pool-1"]["repos"][spec["repo_id"]]["build_archived_at"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        ).isoformat(timespec="seconds")
        save_state(self.cfg, state)
        self._job(self.lean, ["lake", "build"])
        self.assertEqual(len(self.cli.build_archives), 2)
        state = load_state(self.cfg)
        state["sessions"]["pool-1"]["repos"][spec["repo_id"]]["build_archived_at"] = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        ).isoformat(timespec="seconds")
        save_state(self.cfg, state)
        self._job(self.lean, ["lake", "build"])
        self.assertEqual(len(self.cli.build_archives), 2, "only the newest two archives are kept")

    def test_a_failed_job_does_not_archive_and_an_oversize_tree_is_logged(self) -> None:
        self._up(size=1)
        self.cli.job_rc = 7
        self.cli.job_writes = {".lake/build/a.o": b"abc"}
        res = self._job(self.lean, ["lake", "build"])
        self.assertEqual(res.exit_code, 7)
        self.assertEqual(self.cli.build_archives, {})
        self.cli.job_rc = 0
        self.cfg.pool_build_max_bytes = 4
        self.cli.job_writes = {".lake/build/a.o": b"abcdef"}
        self._job(self.lean, ["lake", "build"])
        self.assertEqual(self.cli.build_archives, {})
        self.assertTrue(self.cli.build_skips)
        log = (self.state / "pool" / "build.jsonl").read_text()
        self.assertIn('"action": "skip"', log)
        self.assertNotIn("?", log)

    def test_the_current_job_does_not_wait_for_the_background_pool_boot(self) -> None:
        boot_started = threading.Event()
        release_boot = threading.Event()

        def _blocked(cfg, cli, size=None):
            boot_started.set()
            release_boot.wait()
            return pool_up(cfg, cli, size)

        with mock.patch("fleet.colab_pool.pool_up", _blocked), ThreadPoolExecutor(max_workers=1) as executor:
            job = executor.submit(self._job, self.lean, ["lake", "build"])
            try:
                self.assertTrue(boot_started.wait(timeout=30), "background pool boot never started")
                res = job.result(timeout=30)
                self.assertEqual(res.exit_code, 0, res.stderr)
                self.assertNotEqual(res.session, "pool-1")
                self.assertIn(("stop", res.session), self.cli.calls)
            finally:
                release_boot.set()
                self._join_warm()
        self.assertIn("pool-1", self.cli.alive)

    def test_idle_defaults_and_the_example_config_name_them(self) -> None:
        defaults = ColabConfig()
        self.assertEqual(
            (defaults.pool_push_idle_min, defaults.pool_on_pace_idle_min, defaults.pool_tick_ease_idle_min),
            (60.0, 30.0, 15.0),
        )
        self.assertEqual(defaults.pool_build_max_bytes, 3 * 1024**3)
        example = Path(__file__).resolve().parent.parent / "docs/examples/colab.toml"
        text = example.read_text()
        for knob in ("push_idle_min", "on_pace_idle_min", "tick_ease_idle_min", "build_max_gb"):
            self.assertIn(knob, text)
        loaded = ColabConfig.load(example)
        self.assertEqual(
            (loaded.pool_push_idle_min, loaded.pool_on_pace_idle_min, loaded.pool_tick_ease_idle_min, loaded.pool_build_max_bytes),
            (60.0, 30.0, 15.0, 3 * 1024**3),
        )

    def test_tick_cli_and_the_plist(self) -> None:
        import contextlib

        with mock.patch("fleet.colab_pool.pool_tick", return_value={"actions": [], "want": 0, "pace": "PUSH", "cap": 2}) as tick:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = colab_main(["--config", _write_toml(self.base, self.state, str(self.lean)), "pool", "tick"])
        self.assertEqual(rc, 0)
        self.assertIn("held", buf.getvalue())
        self.assertTrue(tick.called)
        plist = Path(__file__).resolve().parent.parent / "docs/launchd/com.example.colab-pool-tick.plist"
        body = plist.read_text()
        self.assertIn("REPLACE_HOME", body)
        self.assertIn("<integer>300</integer>", body)
        self.assertNotIn("StartCalendarInterval", body)
        self.assertIn("pool", body)
        self.assertIn("tick", body)
        doc = (Path(__file__).resolve().parent.parent / "docs/colab-lane.md").read_text()
        self.assertIn("com.example.colab-pool-tick", doc)
        self.assertIn("pool tick", doc)


class LakeArtifactCacheTests(PoolCase):
    def test_pool_lake_build_exports_cache_env_and_manifest(self) -> None:
        self._up(size=1)
        result = self._job(self.lean, ["lake", "build"])
        self.assertEqual(result.exit_code, 0)
        job = self.cli.job_cfg["job"]
        self.assertEqual(job["env_overrides"]["LAKE_ARTIFACT_CACHE"], "true")
        self.assertEqual(job["env_overrides"]["LAKE_CACHE_DIR"], "/content/pool/lake-cache")
        manifest = load_manifest(self.state, result.job_id)
        self.assertTrue(manifest["artifact_cache"])

    def test_one_shot_lake_build_exports_content_lake_cache(self) -> None:
        result = self._job(self.lean, ["lake", "build"], gpu="T4")
        job = self.cli.job_cfg["job"]
        self.assertEqual(job["env_overrides"]["LAKE_ARTIFACT_CACHE"], "true")
        self.assertEqual(job["env_overrides"]["LAKE_CACHE_DIR"], "/content/lake-cache")
        manifest = load_manifest(self.state, result.job_id)
        self.assertTrue(manifest["artifact_cache"])

    def test_script_wrapper_disables_artifact_cache(self) -> None:
        _write(self.lean, "wrapper.py", "print('ok')\n")
        _track(self.lean, "wrapper.py")
        self._up(size=1)
        result = self._job(self.lean, ["python3", "wrapper.py"])
        env = self.cli.job_cfg["job"]["env_overrides"]
        self.assertEqual(env["LAKE_ARTIFACT_CACHE"], "false")
        self.assertNotIn("LAKE_CACHE_DIR", env)
        self.assertFalse(load_manifest(self.state, result.job_id)["artifact_cache"])

    def test_dev_artifact_cache_disabled_matches_wrapper(self) -> None:
        self.cfg = ColabConfig(
            state_dir=self.state,
            pool_cache_repos=(str(self.lean),),
            balance_floor_cu=100.0,
            daily_budget_cu=100.0,
            lean_dev_artifact_cache=False,
        )
        self._up(size=1)
        result = self._job(self.lean, ["lake", "build"])
        env = self.cli.job_cfg["job"]["env_overrides"]
        self.assertEqual(env["LAKE_ARTIFACT_CACHE"], "false")
        self.assertNotIn("LAKE_CACHE_DIR", env)
        self.assertFalse(load_manifest(self.state, result.job_id)["artifact_cache"])


_DARWIN_ALIVE_PATCH = (
    "def alive(p):\n"
    "    try:\n"
    "        os.kill(int(p), 0)\n"
    "        return True\n"
    "    except (OSError, ValueError):\n"
    "        return False"
)


def _auto_watch_proc_script(code: str) -> str:
    if sys.platform != "darwin":
        return code
    needle = (
        "def alive(p):\n"
        "    try:\n"
        '        stat_txt = open(f"/proc/{p}/stat", encoding="utf-8").read()\n'
        '        state = stat_txt.split(")")[-1].split()[0]\n'
        '        return state not in ("Z", "X")\n'
        "    except OSError:\n"
        "        return False"
    )
    return code.replace(needle, _DARWIN_ALIVE_PATCH)


def _run_remote_auto_watch(
    out_dir: Path,
    *,
    pid: str,
    poll_s: int = 1,
    slice_s: int = 2,
    watch_token: str = "watch-a",
    log_text: str = "",
    exit_code: str | None = None,
    offset: int | None = None,
) -> subprocess.CompletedProcess[str]:
    from fleet.colab_auto import AUTO_EXIT_SENTINEL, REMOTE_AUTO_WATCH_TEMPLATE

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "pid").write_text(pid + "\n")
    if log_text:
        (out_dir / "run.log").write_text(log_text)
    if exit_code is not None:
        (out_dir / "exit_code").write_text(exit_code + "\n")
    if offset is not None:
        (out_dir / ".watch_offset").write_text(str(offset) + "\n")
    code = _auto_watch_proc_script(
        REMOTE_AUTO_WATCH_TEMPLATE.format(
            poll_s=poll_s,
            slice_s=slice_s,
            sentinel=AUTO_EXIT_SENTINEL,
            out_dir=str(out_dir),
            watch_token=watch_token,
        )
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )


class AutoWatchSliceTests(unittest.TestCase):
    def test_remote_auto_watch_slice_s(self) -> None:
        from fleet.colab_auto import remote_auto_watch_slice_s

        self.assertEqual(remote_auto_watch_slice_s(900), 780)
        self.assertEqual(remote_auto_watch_slice_s(100), 30)
        self.assertEqual(remote_auto_watch_slice_s(20), 30)

    def test_remote_watch_live_pid_respects_slice(self) -> None:
        from fleet.colab_auto import AUTO_EXIT_SENTINEL

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            t0 = time.monotonic()
            proc = _run_remote_auto_watch(
                out_dir,
                pid=str(os.getpid()),
                poll_s=1,
                slice_s=2,
                log_text="build line\n",
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 0)
            self.assertLess(elapsed, 5.0)
            self.assertIn("build line\n", proc.stdout)
            self.assertNotIn(AUTO_EXIT_SENTINEL, proc.stdout)
            self.assertEqual((out_dir / ".watch_offset").read_text().strip(), str(len("build line\n")))

    def test_remote_watch_dead_pid_prints_sentinel(self) -> None:
        from fleet.colab_auto import AUTO_EXIT_SENTINEL

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            proc = _run_remote_auto_watch(
                out_dir,
                pid="999999999",
                log_text="tail\n",
                exit_code="0",
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("tail\n", proc.stdout)
            self.assertIn(f"{AUTO_EXIT_SENTINEL}0", proc.stdout)

    def test_stale_watch_token_ends_without_advancing_offset(self) -> None:
        from fleet.colab_auto import AUTO_EXIT_SENTINEL, REMOTE_AUTO_WATCH_TEMPLATE

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            log = "hello"
            (out_dir / "run.log").write_text(log)
            (out_dir / "pid").write_text(f"{os.getpid()}\n")
            (out_dir / ".watch_offset").write_text("0\n")
            code = _auto_watch_proc_script(
                REMOTE_AUTO_WATCH_TEMPLATE.format(
                    poll_s=1,
                    slice_s=30,
                    sentinel=AUTO_EXIT_SENTINEL,
                    out_dir=str(out_dir),
                    watch_token="watch-a",
                )
            )
            child = subprocess.Popen(
                [sys.executable, "-c", code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.3)
            (out_dir / ".watch_token").write_text("watch-b")
            stdout, _stderr = child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0)
            self.assertNotIn(AUTO_EXIT_SENTINEL, stdout)
            self.assertEqual((out_dir / ".watch_offset").read_text().strip(), str(len(log)))

    def test_stream_auto_watch_reassembles_slices(self) -> None:
        from fleet.colab_auto import AUTO_EXIT_SENTINEL, stream_auto_watch

        payloads = ["line one\n", "line two\n", f"line three\n{AUTO_EXIT_SENTINEL}42\n"]

        class FakeCLI(ColabCLI):
            def __init__(self) -> None:
                super().__init__("/fake/colab")
                self.calls = 0

            def exec_code_stream(self, session, code, timeout=0, hard_timeout=900, on_stdout=None):
                idx = self.calls
                self.calls += 1
                stdout = payloads[idx]
                if on_stdout:
                    on_stdout(stdout)
                return CmdResult(0, stdout, "")

        out = io.StringIO()
        finished, rc, session_lost = stream_auto_watch(
            FakeCLI(),
            "sess",
            out_dir="/content/out",
            poll_interval_s=2,
            out=out,
            err=io.StringIO(),
            mac_slice_s=900,
            session_still_usable=lambda: True,
        )
        self.assertTrue(finished)
        self.assertEqual(rc, 42)
        self.assertFalse(session_lost)
        self.assertEqual(out.getvalue(), "line one\nline two\nline three\n")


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
