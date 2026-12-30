"""Focused tests for the Fleet Colab compute lane: routing, guardrails, dry-run, and lifecycle."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from fleet.colab import (
    CmdResult,
    ColabCLI,
    ColabConfig,
    ColabError,
    JobSpec,
    UsageInfo,
    append_ledger,
    dry_run_plan,
    fetch_job,
    format_dry_run_plan,
    load_ledger,
    load_manifest,
    main as colab_main,
    save_manifest,
    stop_job,
    submit_job,
    watch_job,
)
from fleet.colab_guard import (
    BudgetGuardError,
    GpuGuardError,
    UploadGuardError,
    check_budget_and_floor,
    check_colab_availability,
    daily_cu_spent,
    resolve_upload_files,
    validate_gpu_request,
    write_usage_cache,
)
from fleet.colab_routing import (
    RoutingConfig,
    RoutingInputs,
    append_routing_decision,
    count_heavy_slot_waiting,
    decide_route,
)


class FakeColabCLI(ColabCLI):
    """In-memory stand-in for ``colab --auth adc`` that records every invocation."""

    def __init__(self, balances: list[float] | None = None) -> None:
        super().__init__("/fake/colab", auth="adc")
        self.calls: list[tuple[str, ...]] = []
        self._balances = list(balances if balances is not None else [2400.0])
        self._bal_idx = 0
        self.watch_responses: list[CmdResult] = []
        self.status_responses: list[CmdResult] = []
        self.pack_response = CmdResult(0, "packed\n", "")
        self.download_payload: dict[str, bytes] = {"out/run.log": b"hello\n", "out/exit_code": b"0\n"}
        self.ls_entries: dict[str, list[str]] = {}
        self.remote_files: dict[str, bytes] = {}

    def usage(self, timeout: int = 120) -> UsageInfo:
        self.calls.append(("usage",))
        bal = self._balances[min(self._bal_idx, len(self._balances) - 1)]
        self._bal_idx += 1
        return UsageInfo(
            balance_cu=bal,
            rate_per_hour=0.08,
            active_assignments=1,
            raw_output=f"Current balance: {bal:.2f} compute units\nUsage rate: 0.08/hr\nActive assignments: 1\n",
        )

    def new_session(self, session: str, gpu: str = "CPU", *, high_mem: bool = False, timeout: int = 900) -> CmdResult:
        args = ["new", "-s", session]
        if gpu.upper() != "CPU":
            args.extend(["--gpu", gpu.upper()])
        if high_mem:
            args.append("--high-mem")
        self.calls.append(tuple(args))
        return CmdResult(0, f"created {session}", "")

    def drivemount(self, session: str, mount_path: str = "/content/drive", timeout: int = 300) -> CmdResult:
        self.calls.append(("drivemount", "-s", session, mount_path))
        return CmdResult(0, "mounted", "")

    def upload(self, session: str, local_path: str, remote_path: str, timeout: int = 900) -> CmdResult:
        self.calls.append(("upload", "-s", session, remote_path))
        return CmdResult(0, "uploaded", "")

    def download(self, session: str, remote_path: str, local_path: str, timeout: int = 1800) -> CmdResult:
        self.calls.append(("download", "-s", session, remote_path))
        if remote_path in self.remote_files:
            Path(local_path).write_bytes(self.remote_files[remote_path])
            return CmdResult(0, "downloaded", "")
        if not remote_path.endswith("/out.tar.gz"):
            return CmdResult(1, "", "file not found")
        with tarfile.open(local_path, "w:gz") as tf:
            for name, data in self.download_payload.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return CmdResult(0, "downloaded", "")

    def ls(self, session: str, remote_path: str, timeout: int | float = 60) -> CmdResult:
        self.calls.append(("ls", "-s", session, remote_path))
        if remote_path not in self.ls_entries:
            return CmdResult(1, "", "directory not found")
        return CmdResult(0, "".join(f"{name}\n" for name in self.ls_entries[remote_path]), "")

    def exec_code(self, session: str, code: str, timeout: int = 600) -> CmdResult:
        tag = "exec_other"
        if "JOB FINISHED" in code:
            tag = "exec_watch"
            self.calls.append((tag, session))
            if self.watch_responses:
                return self.watch_responses.pop(0)
            return CmdResult(0, "JOB FINISHED exit_code=0\n", "")
        if "started pid=" in code:
            tag = "exec_launch"
            resuming = "FORCE_RESUME = True" in code
            self.calls.append((tag, session, f"resume={int(resuming)}"))
            return CmdResult(0, f"started pid=1234 gpu=0 checkpoints_found={int(resuming)} resume={int(resuming)}\n", "")
        if "out.tar.gz" in code:
            tag = "exec_pack"
            self.calls.append((tag, session))
            return self.pack_response
        self.calls.append((tag, session))
        return CmdResult(0, "ok\n", "")

    def status(self, session: str, timeout: int = 120) -> CmdResult:
        self.calls.append(("status", session))
        if self.status_responses:
            return self.status_responses.pop(0)
        return CmdResult(0, "active", "")

    def stop(self, session: str, timeout: int = 300) -> CmdResult:
        self.calls.append(("stop", session))
        return CmdResult(0, "stopped", "")


class TestColabRouting(unittest.TestCase):
    """Pure-function routing tests for ``decide_route``."""

    def test_default_stays_local_when_mains_cool_idle(self) -> None:
        cfg = RoutingConfig(queue_threshold=2, hot_chip_c=60.0)
        for colab_ok in (False, True):
            dec = decide_route(
                RoutingInputs(
                    colab_ok=colab_ok,
                    on_battery=False,
                    chip_c=45.0,
                    thermal="nominal",
                    in_use=False,
                    queue_waiting=0,
                ),
                cfg,
            )
            self.assertEqual(dec.target, "local")
            self.assertEqual(dec.exit_code, 1)

    def test_non_opted_jobs_never_route_to_colab(self) -> None:
        cfg = RoutingConfig(queue_threshold=2, hot_chip_c=60.0)
        # Even with huge queue, throttling, and battery, colab_ok=False never picks colab.
        dec_bat = decide_route(
            RoutingInputs(
                colab_ok=False,
                on_battery=True,
                chip_c=85.0,
                thermal="heavy",
                queue_waiting=15,
                local_worker=None,
            ),
            cfg,
        )
        self.assertNotEqual(dec_bat.target, "colab")
        self.assertEqual(dec_bat.target, "local")
        self.assertEqual(dec_bat.exit_code, 1)

        dec_hot = decide_route(
            RoutingInputs(
                colab_ok=False,
                on_battery=False,
                chip_c=85.0,
                thermal="heavy",
                queue_waiting=10,
                local_worker=None,
            ),
            cfg,
        )
        self.assertEqual(dec_hot.target, "local_gentle")
        self.assertEqual(dec_hot.exit_code, 2)

        dec_worker = decide_route(
            RoutingInputs(
                colab_ok=False,
                on_battery=True,
                queue_waiting=10,
                local_worker="worker-a",
            ),
            cfg,
        )
        self.assertEqual(dec_worker.target, "worker-a")
        self.assertEqual(dec_worker.exit_code, 0)

    def test_colab_ok_routes_when_queue_reaches_configurable_threshold(self) -> None:
        cfg = RoutingConfig(queue_threshold=3, hot_chip_c=60.0)
        below = decide_route(
            RoutingInputs(colab_ok=True, chip_c=40.0, thermal="nominal", queue_waiting=2),
            cfg,
        )
        self.assertEqual(below.target, "local")
        self.assertEqual(below.exit_code, 1)

        at_n = decide_route(
            RoutingInputs(colab_ok=True, chip_c=40.0, thermal="nominal", queue_waiting=3),
            cfg,
        )
        self.assertEqual(at_n.target, "colab")
        self.assertEqual(at_n.exit_code, 0)
        self.assertEqual(at_n.stdout_value(), "colab")
        self.assertIn("queue=3>=3", at_n.reason)

    def test_colab_ok_routes_when_hot_throttled_or_on_battery(self) -> None:
        cfg = RoutingConfig(queue_threshold=5, hot_chip_c=60.0)

        hot = decide_route(
            RoutingInputs(colab_ok=True, chip_c=68.0, thermal="nominal", queue_waiting=0),
            cfg,
        )
        self.assertEqual(hot.target, "colab")
        self.assertEqual(hot.exit_code, 0)

        throttled_locked = decide_route(
            RoutingInputs(colab_ok=True, chip_c=65.0, thermal="heavy", in_use=False, locked=True),
            cfg,
        )
        self.assertEqual(throttled_locked.target, "colab")
        self.assertEqual(throttled_locked.exit_code, 0)

        # Mild heat on a locked, unused Mac is ignored per owner's 10 Nov rule.
        mild_locked = decide_route(
            RoutingInputs(colab_ok=True, chip_c=65.0, thermal="nominal", in_use=False, locked=True),
            cfg,
        )
        self.assertEqual(mild_locked.target, "local")
        self.assertEqual(mild_locked.exit_code, 1)

        battery = decide_route(
            RoutingInputs(colab_ok=True, on_battery=True, chip_c=40.0, thermal="nominal"),
            cfg,
        )
        self.assertEqual(battery.target, "colab")
        self.assertEqual(battery.exit_code, 0)
        self.assertIn("on_battery", battery.triggers)

    def test_colab_unavailable_falls_back_gracefully_with_reason(self) -> None:
        cfg = RoutingConfig(queue_threshold=2, hot_chip_c=60.0)
        dec = decide_route(
            RoutingInputs(
                colab_ok=True,
                chip_c=75.0,
                thermal="heavy",
                queue_waiting=4,
                local_worker=None,
                colab_available=False,
                colab_unavailable_reason="daily budget exhausted",
            ),
            cfg,
        )
        self.assertEqual(dec.target, "local_gentle")
        self.assertEqual(dec.exit_code, 2)
        self.assertIn("daily budget exhausted", dec.reason)

    def test_remote_run_never_offloads(self) -> None:
        dec = decide_route(
            RoutingInputs(colab_ok=True, remote_run=True, on_battery=True, queue_waiting=10),
            RoutingConfig(queue_threshold=1),
        )
        self.assertEqual(dec.target, "local")
        self.assertEqual(dec.exit_code, 1)

    def test_decision_log_and_queue_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            qdir = root / "queue"
            qdir.mkdir()
            me = os.getpid()
            (qdir / f"{me}.json").write_text(json.dumps({"pid": me, "state": "waiting"}))
            (qdir / "999999998.json").write_text(json.dumps({"pid": 999999998, "state": "waiting"}))
            (qdir / "proc.json").write_text(json.dumps({"pid": me, "state": "processing"}))
            self.assertEqual(count_heavy_slot_waiting(root, check_pid_alive=True), 1)
            self.assertEqual(count_heavy_slot_waiting(root, check_pid_alive=False), 2)

            log = root / "routing-decisions.jsonl"
            inp = RoutingInputs(colab_ok=True, queue_waiting=3, chip_c=50.0, thermal="nominal")
            cfg = RoutingConfig(queue_threshold=2)
            dec = decide_route(inp, cfg)
            self.assertTrue(append_routing_decision(log, dec, inp, cfg, label="sim"))
            row = json.loads(log.read_text().strip())
            self.assertEqual(row["target"], "colab")
            self.assertEqual(row["label"], "sim")
            self.assertEqual(row["queue_waiting"], 3)
            self.assertTrue(row["colab_ok"])


class TestBudgetFloorAndGpuGuardrails(unittest.TestCase):
    def test_daily_cu_spent_counts_only_target_utc_day(self) -> None:
        rows = [
            {"at": "2026-11-29T23:59:00+00:00", "event": "stop", "cu_spent": 90.0},
            {"at": "2026-11-30T01:00:00+00:00", "event": "stop", "cu_spent": 12.5},
            {"at": "2026-11-30T01:01:00+00:00", "event": "run_end", "cu_spent": 12.5},  # summary ignored
            {"at": "2026-11-30T05:00:00+00:00", "event": "stop", "cu_spent": 7.25},
        ]
        self.assertEqual(daily_cu_spent(rows, day_utc="2026-11-30"), 19.75)

    def test_budget_and_floor_refusals(self) -> None:
        ok = check_budget_and_floor(1200.0, 20.0, floor_cu=600.0, daily_budget_cu=100.0, day_utc="2026-11-30")
        self.assertTrue(ok.ok)
        self.assertEqual(ok.remaining_today_cu, 80.0)

        under_floor = check_budget_and_floor(599.9, 0.0, floor_cu=600.0, daily_budget_cu=100.0)
        self.assertFalse(under_floor.ok)
        self.assertIn("under the floor", under_floor.reason)

        missing_bal = check_budget_and_floor(None, 0.0, floor_cu=600.0, daily_budget_cu=100.0)
        self.assertFalse(missing_bal.ok)
        self.assertIn("cannot read", missing_bal.reason)

        over_daily = check_budget_and_floor(2000.0, 100.0, floor_cu=600.0, daily_budget_cu=100.0)
        self.assertFalse(over_daily.ok)
        self.assertIn("daily budget exhausted", over_daily.reason)

        est_over = check_budget_and_floor(2000.0, 90.0, floor_cu=600.0, daily_budget_cu=100.0, estimated_cu=15.0)
        self.assertFalse(est_over.ok)
        self.assertIn("exceeds remaining daily budget", est_over.reason)

    def test_gpu_defaults_to_cpu_and_validates_explicit_opt_in(self) -> None:
        self.assertEqual(validate_gpu_request(None), "CPU")
        self.assertEqual(validate_gpu_request(""), "CPU")
        self.assertEqual(validate_gpu_request("cpu"), "CPU")
        self.assertEqual(validate_gpu_request("l4"), "L4")
        with self.assertRaises(GpuGuardError):
            validate_gpu_request("B200")
        with self.assertRaises(GpuGuardError):
            validate_gpu_request("H100", allowed_gpus=("T4", "L4"))

    def test_cached_availability_respects_budget_and_floor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=50.0)
            write_usage_cache(state, UsageInfo(balance_cu=1500.0, rate_per_hour=0.08, active_assignments=0, raw_output=""))
            ok, _ = check_colab_availability(cfg, probe_live=False)
            self.assertTrue(ok)

            append_ledger(state, {"event": "stop", "cu_spent": 55.0})
            ok2, why2 = check_colab_availability(cfg, probe_live=False)
            self.assertFalse(ok2)
            self.assertIn("daily budget exhausted", why2)


class TestUploadAllowListGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "project"
        self.root.mkdir()
        (self.root / "run.py").write_text("print('ok')\n")
        (self.root / "lib").mkdir()
        (self.root / "lib" / "math_util.py").write_text("def f(x): return x + 1\n")
        (self.root / "lib" / "__pycache__").mkdir()
        (self.root / "lib" / "__pycache__" / "math_util.cpython-315.pyc").write_bytes(b"\x00\x01")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_allows_explicit_safe_paths_only(self) -> None:
        files = resolve_upload_files(self.root, ["run.py", "lib"])
        self.assertEqual(files, ["lib/math_util.py", "run.py"])

    def test_refuses_empty_allow_list(self) -> None:
        with self.assertRaises(UploadGuardError):
            resolve_upload_files(self.root, [])

    def test_refuses_private_health_learner_and_credential_files(self) -> None:
        forbidden_cases = [
            ".env",
            ".env.local",
            "credentials.json",
            "service_account_prod.json",
            "id_rsa",
            "tls.pem",
            "health_export.csv",
            "patient_records/cohort.json",
            "learner_data/scores.csv",
            "students/grades.csv",
            "private/notes.txt",
        ]
        for rel in forbidden_cases:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("dummy\n")
            with self.subTest(rel=rel):
                with self.assertRaises(UploadGuardError):
                    resolve_upload_files(self.root, [rel])

    def test_refuses_private_file_nested_inside_allowed_dir(self) -> None:
        (self.root / "lib" / ".env").write_text("FOO=bar\n")
        with self.assertRaises(UploadGuardError):
            resolve_upload_files(self.root, ["lib"])

    def test_refuses_secret_content_without_printing_secret(self) -> None:
        fake_key = "AKIA" + "1234567890ABCDEF"
        (self.root / "config.txt").write_text(f"key = {fake_key}\n")
        with self.assertRaises(UploadGuardError) as ctx:
            resolve_upload_files(self.root, ["config.txt"])
        self.assertIn("aws_access_key", str(ctx.exception))
        self.assertNotIn(fake_key, str(ctx.exception))

    def test_refuses_traversal_and_symlink_escape(self) -> None:
        outside = Path(self._td.name) / "outside.txt"
        outside.write_text("outside\n")
        link = self.root / "escape.txt"
        link.symlink_to(outside)
        with self.assertRaises(UploadGuardError):
            resolve_upload_files(self.root, ["escape.txt"])
        with self.assertRaises(UploadGuardError):
            resolve_upload_files(self.root, ["../outside.txt"])
        with self.assertRaises(UploadGuardError):
            resolve_upload_files(self.root, [str(outside)])

    def test_refuses_protected_home_roots(self) -> None:
        docs = Path.home() / "Documents"
        if docs.exists():
            with self.assertRaises(UploadGuardError):
                resolve_upload_files(docs, ["anything.txt"])

    def test_refuses_configured_extra_deny_pattern(self) -> None:
        (self.root / "internal.csv").write_text("a,b\n1,2\n")
        with self.assertRaises(UploadGuardError):
            resolve_upload_files(self.root, ["internal.csv"], extra_deny_patterns=("*.csv",))


class TestDryRunAndLifecycle(unittest.TestCase):
    def test_dry_run_shows_files_and_target_without_calling_colab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "work"
            src.mkdir()
            (src / "sim.py").write_text("print('hi')\n")
            (src / ".env").write_text("SECRET=1\n")
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)
            write_usage_cache(state, UsageInfo(2400.0, 0.16, 1, ""))
            fake = FakeColabCLI()

            spec = JobSpec(
                job_id="demo-dry",
                command=["python", "sim.py"],
                source_dir=src,
                allow_paths=["sim.py"],
            )
            plan = dry_run_plan(spec, cfg, fake, probe_usage=False)
            self.assertEqual(plan["where"], "colab (CPU)")
            self.assertEqual(plan["files"], ["sim.py"])
            self.assertTrue(plan["budget"]["ok"])
            self.assertEqual(fake.calls, [])
            rendered = format_dry_run_plan(plan)
            self.assertIn("colab (CPU)", rendered)
            self.assertIn("sim.py", rendered)

            # Dry-run CLI refuses .env
            rc = colab_main(
                [
                    "run",
                    "--dry-run",
                    "--dir",
                    str(src),
                    "--allow",
                    ".env",
                    "--",
                    "python",
                    "sim.py",
                ]
            )
            self.assertEqual(rc, 2)

    def test_submit_watch_disconnect_resume_fetch_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "work"
            src.mkdir()
            (src / "sim.py").write_text("print('step')\n")
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0, max_runtimes=1)
            fake = FakeColabCLI(balances=[2400.0, 2399.9, 2399.9, 2399.85])
            # First watch drops and status reports session gone; second watch (after auto-resume) finishes.
            fake.watch_responses = [
                CmdResult(1, "[12:00:00] alive\n", "connection dropped"),
                CmdResult(0, "resumed!\nJOB FINISHED exit_code=0\n", ""),
            ]
            fake.status_responses = [CmdResult(1, "", "session not found")]

            spec = JobSpec(
                job_id="smoke-res",
                command=["python", "sim.py"],
                source_dir=src,
                allow_paths=["sim.py"],
                gpu="CPU",
                use_drive=True,
                max_restarts=2,
            )
            mf = submit_job(spec, cfg, fake)
            self.assertEqual(mf["gpu"], "CPU")
            # Default CPU run must NOT pass --gpu to `colab new`.
            self.assertIn(("new", "-s", "smoke-res"), fake.calls)
            self.assertIn(("drivemount", "-s", "smoke-res", "/content/drive"), fake.calls)

            buf = io.StringIO()
            finished, rc = watch_job("smoke-res", cfg, fake, max_reattach=1, stream=buf)
            self.assertTrue(finished)
            self.assertEqual(rc, 0)
            # Confirm attempt 2 session was provisioned with resume=1.
            self.assertIn(("new", "-s", "smoke-res-r2"), fake.calls)
            self.assertIn(("exec_launch", "smoke-res-r2", "resume=1"), fake.calls)

            out_dir = fetch_job("smoke-res", cfg, fake)
            self.assertTrue((out_dir / "run.log").is_file())
            self.assertEqual((out_dir / "exit_code").read_text().strip(), "0")
            self.assertEqual(load_manifest(state, "smoke-res")["fetch_method"], "tar")

            stop_info = stop_job("smoke-res", cfg, fake)
            self.assertGreater(stop_info["cu_spent"], 0.0)
            saved = load_manifest(state, "smoke-res")
            self.assertEqual(saved["attempt"], 2)
            self.assertEqual(saved["exit_code"], 0)
            ledger = load_ledger(state)
            self.assertTrue(any(r.get("event") == "resume" for r in ledger))
            self.assertTrue(any(r.get("event") == "stop" for r in ledger))

    def test_submit_refuses_under_floor_and_logs_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "work"
            src.mkdir()
            (src / "sim.py").write_text("print('hi')\n")
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)
            fake = FakeColabCLI(balances=[550.0])
            spec = JobSpec(job_id="low-bal", command=["python", "sim.py"], source_dir=src, allow_paths=["sim.py"])
            with self.assertRaises(BudgetGuardError):
                submit_job(spec, cfg, fake)
            self.assertTrue(any(r.get("event") == "refused" for r in load_ledger(state)))

    def test_git_ref_staging_excludes_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "tracked.py").write_text("print('tracked')\n")
            subprocess.run(["git", "-C", str(repo), "add", "tracked.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            (repo / "untracked.py").write_text("print('untracked')\n")

            state = Path(td) / "state"
            cfg = ColabConfig(state_dir=state)
            write_usage_cache(state, UsageInfo(2400.0, 0.08, 0, ""))
            spec = JobSpec(
                job_id="git-ref-test",
                command=["python", "tracked.py"],
                git_ref="HEAD",
                repo_dir=repo,
                allow_paths=["tracked.py"],
            )
            plan = dry_run_plan(spec, cfg)
            self.assertEqual(plan["files"], ["tracked.py"])
            self.assertTrue(plan["source"].startswith("git:HEAD"))

    def test_rendered_remote_templates_compile_cleanly(self) -> None:
        from fleet.colab import (
            REMOTE_LAUNCH_TEMPLATE,
            REMOTE_PACK_OUT,
            REMOTE_STATUS_TEMPLATE,
            REMOTE_WATCH_TEMPLATE,
        )

        launch = REMOTE_LAUNCH_TEMPLATE.format(
            job_id="smoke-1",
            cmd=["python", "run.py"],
            requirements_file="requirements.txt",
            pip_packages=["numpy"],
            drive_checkpoint_dir="/content/drive/MyDrive/colab-runs/smoke-1/checkpoints",
            drive_out_dir="/content/drive/MyDrive/colab-runs/smoke-1/out",
            force_resume=False,
        )
        compile(launch, "<remote_launch>", "exec")
        compile(REMOTE_WATCH_TEMPLATE.format(poll_s=5), "<remote_watch>", "exec")
        compile(
            REMOTE_STATUS_TEMPLATE.format(drive_checkpoint_dir="/content/drive/MyDrive/colab-runs/smoke-1/checkpoints"),
            "<remote_status>",
            "exec",
        )
        from fleet.colab import REMOTE_PROBE_TEMPLATE

        compile(
            REMOTE_PROBE_TEMPLATE.format(drive_checkpoint_dir="/content/drive/MyDrive/colab-runs/smoke-1/checkpoints"),
            "<remote_probe>",
            "exec",
        )
        compile(REMOTE_PACK_OUT, "<remote_pack_out>", "exec")


class JobIdFromRelativeDirTest(unittest.TestCase):
    def test_dot_dir_dry_run_gets_a_job_id(self):
        import subprocess, tempfile
        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as d:
            work = Path(d) / "simdir"
            work.mkdir()
            (work / "run.py").write_text("print(1)\n")
            env = dict(os.environ, HOME=d)
            r = subprocess.run([str(repo / "bin/colab-run"), "run", "--dry-run", "--dir", ".",
                                "--allow", "run.py", "--floor", "0", "--", "python3", "run.py"],
                               cwd=work, env=env, capture_output=True, text=True, timeout=120)
            self.assertNotIn("at least one alphanumeric", r.stdout + r.stderr)
            self.assertIn("simdir", r.stdout + r.stderr)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)


class TestColabEligibility(unittest.TestCase):
    """Tests for the eligibility kernel ``fleet.colab_eligible.classify`` and CLI."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.home = self.base / "home"
        self.home.mkdir()
        (self.home / "Projects").mkdir()
        self.repo = self.home / "Projects" / "demo-sim"
        _init_git_repo(self.repo)
        (self.repo / "main.py").write_text("print('ok')\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "main.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        self.cfg = ColabConfig(state_dir=self.base / "state", auto_enabled=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_eligible_compute_tools_and_toolchains(self) -> None:
        from fleet.colab_eligible import classify

        cases = [
            (["cargo", "test"], {"rust"}),
            (["rustc", "main.rs"], {"rust"}),
            (["python", "main.py"], {"python"}),
            (["python3", "-m", "pytest"], {"python"}),
            (["python3", "-m", "unittest"], {"python"}),
            (["pytest", "-q"], {"python"}),
            (["uv", "run", "pytest"], {"python", "uv"}),
            (["lake", "build"], {"lean"}),
            (["lean", "Main.lean"], {"lean"}),
            (["node", "index.js"], {"node"}),
            (["npm", "test"], {"node"}),
            (["npm", "run", "build"], {"node"}),
            (["npx", "vitest", "run"], {"node"}),
            (["pnpm", "test"], {"node", "pnpm"}),
            (["pnpm", "run", "lint"], {"node", "pnpm"}),
            (["julia", "sim.jl"], {"julia"}),
            (["Rscript", "fit.R"], {"r"}),
            (["R", "--vanilla"], {"r"}),
            (["make", "test"], {"make"}),
            (["bash", "-c", "cargo build && pytest"], {"rust", "python"}),
            (["sh", "-c", "cd sub && python3 main.py"], {"python"}),
        ]
        for cmd, expected_tc in cases:
            with self.subTest(cmd=cmd):
                elig, reason, tc = classify(cmd, self.repo, self.env, config=self.cfg)
                self.assertTrue(elig, f"{cmd} should be eligible: {reason}")
                self.assertEqual(tc, expected_tc)

    def test_non_git_dirs_are_ineligible(self) -> None:
        from fleet.colab_eligible import classify

        # Auto routing uploads git-tracked files only, so a plain folder is never bundled
        # (security review, 2 Dec 2026), even inside ~/Projects.
        proj_sub = self.home / "Projects" / "plain-sim"
        proj_sub.mkdir()
        (proj_sub / "sim.py").write_text("print(1)\n")
        elig, why, _ = classify(["python3", "sim.py"], proj_sub, self.env, config=self.cfg)
        self.assertFalse(elig)
        self.assertIn("git worktree", why)

        outside = self.base / "not-a-repo"
        outside.mkdir()
        (outside / "sim.py").write_text("print(1)\n")
        elig2, why2, _ = classify(["python3", "sim.py"], outside, self.env, config=self.cfg)
        self.assertFalse(elig2)
        self.assertIn("git worktree", why2)

    def test_tricky_shell_and_macos_tools_rejected(self) -> None:
        from fleet.colab_eligible import classify

        elig, reason, _ = classify(["bash", "-c", "cargo build && open x"], self.repo, self.env, config=self.cfg)
        self.assertFalse(elig)
        self.assertIn("open", reason)

        elig_sub, reason_sub, _ = classify(
            ["bash", "-c", "cargo build && echo $(osascript -e '1')"],
            self.repo,
            self.env,
            config=self.cfg,
        )
        self.assertFalse(elig_sub)
        self.assertTrue("osascript" in reason_sub or "echo" in reason_sub, reason_sub)

        macos_tools = [
            "xcodebuild", "swift", "xcrun", "codesign", "open", "osascript",
            "lockf", "launchctl", "pmset", "security", "defaults", "diskutil",
            "mdfind", "sips",
        ]
        for tool in macos_tools:
            with self.subTest(tool=tool):
                ok, why, _ = classify([tool, "--help"], self.repo, self.env, config=self.cfg)
                self.assertFalse(ok)
                self.assertIn("macOS-only", why)

    def test_forbidden_arg_and_env_paths_rejected(self) -> None:
        from fleet.colab_eligible import classify

        bad_arg_cmds = [
            ["python3", "script.py", "/Volumes/x"],
            ["python3", "script.py", "~/Desktop/data.csv"],
            ["python3", "script.py", "~/Documents/notes.txt"],
            ["python3", "script.py", "~/Library/Caches/foo"],
            ["python3", "script.py", f"{self.home}/Library/Mobile Documents/com~apple~CloudDocs/a.txt"],
            ["bash", "-c", "cargo test > /Volumes/drive/out.log"],
        ]
        for cmd in bad_arg_cmds:
            with self.subTest(cmd=cmd):
                ok, why, _ = classify(cmd, self.repo, self.env, config=self.cfg)
                self.assertFalse(ok, f"expected ineligible for {cmd}")
                self.assertTrue(
                    any(k in why for k in ("forbidden", "iCloud", "outside")),
                    why,
                )

        # Existing local absolute path outside worktree is rejected, while system interpreter is allowed.
        outside_file = self.base / "local_input.csv"
        outside_file.write_text("a,b\n1,2\n")
        ok_out, why_out, _ = classify(["python3", "main.py", str(outside_file)], self.repo, self.env, config=self.cfg)
        self.assertFalse(ok_out)
        self.assertIn("outside worktree", why_out)

        ok_sys, why_sys, _ = classify(["/usr/bin/python3", "main.py"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok_sys, why_sys)

        # Inherited env pointing at forbidden places is rejected
        for env_extra in (
            {"DATA_DIR": "/Volumes/Vault/data"},
            {"INPUT": "~/Desktop/in.csv"},
        ):
            e = dict(self.env, **env_extra)
            ok_e, why_e, _ = classify(["python3", "main.py"], self.repo, e, config=self.cfg)
            self.assertFalse(ok_e, f"expected env rejection for {env_extra}")
            self.assertIn("env ", why_e)

        # Inherited env pointing at an ordinary local folder is ignored (every login shell has
        # such variables), but the same path assigned on the command itself is refused.
        e = dict(self.env, OUT_FILE=str(outside_file))
        ok_amb, why_amb, _ = classify(["python3", "main.py"], self.repo, e, config=self.cfg)
        self.assertTrue(ok_amb, why_amb)
        ok_asg, why_asg, _ = classify([f"OUT_FILE={outside_file}", "python3", "main.py"], self.repo, self.env, config=self.cfg)
        self.assertFalse(ok_asg)
        self.assertIn("outside worktree", why_asg)

    def test_network_publishing_and_db_commands_rejected(self) -> None:
        from fleet.colab_eligible import classify

        cases = [
            (["git", "push", "origin", "main"], "network/publishing"),
            (["gh", "pr", "list"], "network/publishing"),
            (["curl", "https://example.com/api"], "non-package"),
            (["wget", "https://internal.example.org/file.tar.gz"], "non-package"),
            (["ssh", "worker"], "network/publishing"),
            (["scp", "a", "worker:b"], "network/publishing"),
            (["rsync", "-a", "a/", "worker:b/"], "network/publishing"),
            (["psql", "mydb"], "database"),
            (["prisma", "migrate", "deploy"], "prisma migrate"),
            (["npx", "prisma", "migrate", "dev"], "prisma migrate"),
            (["pnpm", "exec", "prisma", "migrate", "status"], "prisma migrate"),
            (["docker", "build", "."], "database/container"),
            (["cargo", "publish"], "network/publishing"),
            (["npm", "publish"], "network/publishing"),
        ]
        for cmd, expected_substr in cases:
            with self.subTest(cmd=cmd):
                ok, why, _ = classify(cmd, self.repo, self.env, config=self.cfg)
                self.assertFalse(ok, f"{cmd} should be ineligible")
                self.assertIn(expected_substr, why)

    def test_private_data_worktree_colab_deny_and_size_cap_rejected(self) -> None:
        from fleet.colab_eligible import classify

        # .colab-deny at repo root
        deny_marker = self.repo / ".colab-deny"
        deny_marker.write_text("")
        ok, why, _ = classify(["pytest"], self.repo, self.env, config=self.cfg)
        self.assertFalse(ok)
        self.assertIn(".colab-deny", why)
        deny_marker.unlink()

        # Private-data file inside worktree
        for rel in ("patient_records/cohort.json", "health_export.csv", "learner_scores.csv", "financial_q4.csv"):
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("dummy\n")
            ok_p, why_p, _ = classify(["pytest"], self.repo, self.env, config=self.cfg)
            self.assertFalse(ok_p, f"{rel} should flag worktree")
            self.assertIn("private-data", why_p)
            p.unlink()

        # Size cap
        (self.repo / "big.bin").write_bytes(b"x" * 4096)
        subprocess.run(["git", "-C", str(self.repo), "add", "big.bin"], check=True)  # only tracked files count
        small_cfg = ColabConfig(state_dir=self.base / "state", auto_enabled=True, auto_max_bundle_mb=0.001)
        ok_sz, why_sz, _ = classify(["pytest"], self.repo, self.env, config=small_cfg)
        self.assertFalse(ok_sz)
        self.assertIn("cap", why_sz)

    def test_opt_outs_and_toml_config_knobs(self) -> None:
        from fleet.colab_eligible import classify

        for extra_env in ({"HEAVY_SLOT_LOCAL": "1"}, {"REMOTE_RUN": "1"}, {"HEAVY_SLOT_NOW": "1"}):
            ok, _, _ = classify(["pytest"], self.repo, dict(self.env, **extra_env), config=self.cfg)
            self.assertFalse(ok)

        ok_now, why_now, _ = classify(["pytest"], self.repo, self.env, config=self.cfg, now_flag=True)
        self.assertFalse(ok_now)
        self.assertIn("--now", why_now)

        # colab.toml kill switch & extra/deny tools
        toml_path = self.base / "colab.toml"
        toml_path.write_text(
            '[auto]\nenabled = false\nextra_tools = ["zig"]\ndeny_tools = ["make"]\nmax_bundle_mb = 50\n'
        )
        ok_off, why_off, _ = classify(["pytest"], self.repo, self.env, config_path=toml_path)
        self.assertFalse(ok_off)
        self.assertIn("disabled", why_off)

        toml_path.write_text(
            '[auto]\nenabled = true\nextra_tools = ["zig"]\ndeny_tools = ["make"]\nmax_bundle_mb = 50\n'
        )
        ok_zig, _, tc_zig = classify(["zig", "build"], self.repo, self.env, config_path=toml_path)
        self.assertTrue(ok_zig)
        self.assertEqual(tc_zig, {"zig"})
        ok_make, why_make, _ = classify(["make", "test"], self.repo, self.env, config_path=toml_path)
        self.assertFalse(ok_make)
        self.assertIn("deny_tools", why_make)

    def test_cli_eligible_exit_codes_and_json(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "FPATH": "/opt/homebrew/share/zsh/site-functions",
            "DBUS_LAUNCHD_SESSION_BUS_SOCKET": "/var/run/com.apple.launchd.test/unix_domain_listener",
        }

        r_ok = subprocess.run(
            [str(repo / "bin/colab-run"), "eligible", "--json", "--", "npm", "test"],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        data = json.loads(r_ok.stdout)
        self.assertTrue(data["eligible"])
        self.assertEqual(data["toolchain"], ["node"])

        r_no = subprocess.run(
            [str(repo / "bin/colab-run"), "eligible", "--json", "--", "python3", "script.py", "/Volumes/x"],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r_no.returncode, 1, r_no.stdout + r_no.stderr)
        data2 = json.loads(r_no.stdout)
        self.assertFalse(data2["eligible"])
        self.assertIn("/Volumes", data2["reason"])


def _track(repo: Path, *rels: str) -> None:
    for rel in rels:
        subprocess.run(["git", "-C", str(repo), "add", "--", rel], check=True)


def _write(repo: Path, rel: str, text: str = "x\n") -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestColabJobScope(unittest.TestCase):
    """What one job uploads (``resolve_job_scope``) and the refusals that apply to it.

    Owner, 11 Dec 2026: "the infrastructure should automatically look at the job and be like,
    can this just go to Colab?" The scope got narrower (a project's own subtree, or one job's
    state directory) and the rules stayed on whatever is inside it.
    """

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name).resolve()
        self.home = self.base / "home"
        (self.home / "Projects").mkdir(parents=True)
        (self.home / ".local" / "state").mkdir(parents=True)
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        self.cfg = ColabConfig(state_dir=self.base / "colab-state", auto_enabled=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _repo(self, name: str, files: dict[str, str], *, untracked: tuple[str, ...] = ()) -> Path:
        repo = self.home / "Projects" / name
        _init_git_repo(repo)
        for rel, text in files.items():
            _write(repo, rel, text)
        _track(repo, *files)
        for rel in untracked:
            _write(repo, rel)
        return repo

    def _state_job(self, name: str = "sim-job", files: dict[str, str] | None = None) -> Path:
        job = self.home / ".local" / "state" / name
        job.mkdir(parents=True)
        for rel, text in (files or {"surrogate.py": "print(1)\n"}).items():
            _write(job, rel, text)
        return job

    def _classify(self, cmd, cwd, cfg=None, env=None):
        from fleet.colab_eligible import classify

        return classify(cmd, cwd, env or self.env, config=cfg or self.cfg)

    def test_repository_name_is_not_private_data(self) -> None:
        # Every application has a <name>-private working repo, so the name is not evidence.
        repo = self._repo(
            "widget-private",
            {"lakefile.lean": "import Lake\n", "Main.lean": "theorem t : True := trivial\n"},
        )
        ok, why, tc = self._classify(["lake", "build", "X"], repo)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"lean"})
        self.assertNotIn("private-data", why)

        # What is inside the upload still is.
        _write(repo, "patient_cohort.json", "{}\n")
        _track(repo, "patient_cohort.json")
        ok, why, _ = self._classify(["lake", "build", "X"], repo)
        self.assertFalse(ok)
        self.assertIn("private-data", why)
        self.assertIn("patient_cohort.json", why)

    def test_scope_is_the_project_subtree_not_the_worktree(self) -> None:
        from fleet.colab_auto import detect_bootstrap_steps, prepare_auto_bundle

        repo = self._repo(
            "mono",
            {
                "README.md": "monorepo\n",
                "_archive/clinical_reasoning/README.md": "archived notes\n",
                "sims/pyproject.toml": "[project]\nname = 'sims'\n",
                "sims/x.py": "print(1)\n",
                "sims/exp1/plot.py": "print(2)\n",
                "tools/helper.py": "def h():\n    pass\n",
            },
            untracked=("notes/learner_export.csv",),
        )
        sims = repo / "sims"

        # A job started at the worktree root uploads the whole worktree, private files included.
        ok, why, _ = self._classify(["python3", "x.py"], repo)
        self.assertFalse(ok)
        self.assertIn("private-data", why)

        # From the project that holds the code, the scope is that project alone.
        for cwd in (sims, sims / "exp1"):
            with self.subTest(cwd=cwd.name):
                ok, why, _ = self._classify(["python3", "x.py"], cwd)
                self.assertTrue(ok, why)
                self.assertIn("project subtree sims", why)

        bundle = prepare_auto_bundle(sims, self.cfg, command=["python3", "x.py"], home=self.home)
        try:
            self.assertEqual((bundle.kind, bundle.sub_rel, bundle.project_rel), ("git", "", ""))
            self.assertEqual(bundle.root, sims.resolve())
            self.assertEqual(bundle.files, ["exp1/plot.py", "pyproject.toml", "x.py"])
        finally:
            bundle.cleanup()

        # From a directory inside the project the same files go up; only the cwd moves.
        bundle = prepare_auto_bundle(sims / "exp1", self.cfg, command=["python3", "x.py"], home=self.home)
        try:
            self.assertEqual(bundle.files, ["exp1/plot.py", "pyproject.toml", "x.py"])
            self.assertEqual(bundle.sub_rel, "exp1")
        finally:
            bundle.cleanup()

        # A private file elsewhere in the repository does not reach this job; one inside does,
        # tracked or not.
        ok, why, _ = self._classify(["python3", "x.py"], sims)
        self.assertTrue(ok, why)
        untracked_private = _write(sims, "health_export.csv", "a\n")
        ok, why, _ = self._classify(["python3", "x.py"], sims)
        self.assertFalse(ok)
        self.assertIn("private-data", why)
        self.assertIn("untracked", why)
        untracked_private.unlink()
        _write(sims, "learner_scores.csv", "a\n")
        _track(repo, "sims/learner_scores.csv")
        ok, why, _ = self._classify(["python3", "x.py"], sims)
        self.assertFalse(ok)
        self.assertIn("private-data", why)
        self.assertNotIn("untracked", why)
        (sims / "learner_scores.csv").unlink()
        _track(repo, "sims/learner_scores.csv")  # stage the deletion

        # A path the command names inside the worktree is added, and only it.
        named = ["python3", "x.py", "../tools/helper.py"]
        ok, why, _ = self._classify(named, sims)
        self.assertTrue(ok, why)
        bundle = prepare_auto_bundle(sims, self.cfg, command=named, home=self.home)
        try:
            self.assertEqual(bundle.root, repo.resolve())
            self.assertEqual((bundle.sub_rel, bundle.project_rel), ("sims", "sims"))
            self.assertEqual(
                bundle.files,
                ["sims/exp1/plot.py", "sims/pyproject.toml", "sims/x.py", "tools/helper.py"],
            )
            # The project's own marker still drives the toolchain bootstrap.
            names = [s["name"] for s in detect_bootstrap_steps(bundle.root, bundle.sub_rel, {"python"}, bundle.project_rel)]
            self.assertIn("python-pyproject", names)
        finally:
            bundle.cleanup()

        # Naming a private file is refused like having one, and the reason says which file.
        ok, why, _ = self._classify(["python3", "x.py", "../_archive/clinical_reasoning/README.md"], sims)
        self.assertFalse(ok)
        self.assertIn("private-data", why)
        self.assertIn("_archive/clinical_reasoning/README.md", why)

        # .colab-deny in the project directory keeps its jobs local.
        (sims / ".colab-deny").write_text("")
        ok, why, _ = self._classify(["python3", "x.py"], sims / "exp1")
        self.assertFalse(ok)
        self.assertIn(".colab-deny", why)
        (sims / ".colab-deny").unlink()

        # A marker above the worktree root is never used as the project root.
        (self.home / "Projects" / "Makefile").write_text("all:\n")
        plain = self._repo("plain", {"run.py": "print(1)\n"})
        bundle = prepare_auto_bundle(plain, self.cfg, command=["python3", "run.py"], home=self.home)
        try:
            self.assertEqual(bundle.root, plain.resolve())
            self.assertEqual(bundle.files, ["run.py"])
        finally:
            bundle.cleanup()

    def test_size_cap_applies_to_the_scoped_bundle(self) -> None:
        from fleet.colab_auto import prepare_auto_bundle

        repo = self._repo(
            "caprepo",
            {"big.bin": "x" * 4096, "sub/pyproject.toml": "[project]\nname = 's'\n", "sub/x.py": "print(1)\n"},
        )
        small = ColabConfig(state_dir=self.base / "colab-state", auto_enabled=True, auto_max_bundle_mb=0.001)
        ok, why, _ = self._classify(["python3", "x.py"], repo / "sub", cfg=small)
        self.assertTrue(ok, why)
        ok, why, _ = self._classify(["python3", "x.py"], repo, cfg=small)
        self.assertFalse(ok)
        self.assertIn("cap", why)
        with self.assertRaises(UploadGuardError) as ctx:
            prepare_auto_bundle(repo, small, command=["python3", "x.py"], home=self.home)
        self.assertIn("cap", str(ctx.exception))

    def test_state_directory_job(self) -> None:
        import io
        import tarfile

        from fleet.colab_auto import prepare_auto_bundle, unpack_auto_return

        # Owner policy keeps long-job state in ~/.local/state/<job>/, which is not a git worktree.
        job = self._state_job(
            files={
                "surrogate.py": "print(1)\n",
                "runs/last.json": "{}\n",
                ".venv/pyvenv.cfg": "venv\n",
                "__pycache__/a.pyc": "\x00",
            }
        )
        cmd = ["uv", "run", "-q", "--with", "numpy", "--with", "scipy", "python", "-I", "surrogate.py", "0", "out.jsonl", "640"]
        ok, why, tc = self._classify(cmd, job)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"python", "uv"})
        self.assertIn("state directory", why)

        bundle = prepare_auto_bundle(job, self.cfg, command=cmd, home=self.home)
        try:
            self.assertEqual(
                (bundle.kind, bundle.is_git, bundle.sub_rel), ("state", False, "")
            )
            self.assertEqual(bundle.root, job.resolve())
            # The directory alone, minus build and cache directories.
            self.assertEqual(bundle.files, ["runs/last.json", "surrogate.py"])
        finally:
            bundle.cleanup()

        # A path argument inside the directory is fine.
        ok, why, _ = self._classify(["python3", "surrogate.py", "runs/last.json", "runs/out.jsonl"], job)
        self.assertTrue(ok, why)
        ok, why, _ = self._classify(["/usr/bin/python3", "surrogate.py"], job)
        self.assertTrue(ok, why)

        # A path argument outside it is not, existing or not, relative or absolute.
        other = self._state_job("other-job", files={"data.csv": "a\n"})
        for bad in (
            ["python3", "surrogate.py", "../other-job/data.csv"],
            ["python3", "surrogate.py", str(other / "data.csv")],
            ["python3", "surrogate.py", "/tmp/nowhere/out.jsonl"],
            [f"OUT=../other-job/{job.name}", "python3", "surrogate.py"],
        ):
            with self.subTest(cmd=bad):
                ok, why, _ = self._classify(bad, job)
                self.assertFalse(ok)
                self.assertIn("outside the job directory", why)

        # Only a direct child of ~/.local/state counts: not the parent, a subdirectory, a
        # link to somewhere else, or a plain folder.
        ok, why, _ = self._classify(cmd, self.home / ".local" / "state")
        self.assertFalse(ok)
        self.assertIn("git worktree", why)
        (job / "sub").mkdir()
        ok, why, _ = self._classify(cmd, job / "sub")
        self.assertFalse(ok)
        (job / "sub").rmdir()
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (self.home / ".local" / "state" / "linked").symlink_to(elsewhere, target_is_directory=True)
        ok, why, _ = self._classify(cmd, self.home / ".local" / "state" / "linked")
        self.assertFalse(ok)
        # A plain folder under ~/Projects is still not a job location.
        plain = self.base / "plain"
        plain.mkdir()
        ok, why, _ = self._classify(cmd, plain)
        self.assertFalse(ok)
        self.assertIn("git worktree", why)

        # Results come back through the manifest diff and never overwrite a local change.
        baseline = {"runs/last.json": {"size": 2, "sha256": "0" * 64}}  # not the local file's hash
        ret = self.base / "return.tar.gz"
        with tarfile.open(ret, "w:gz") as tf:
            for name, data in (("out.jsonl", b"{}\n"), ("runs/last.json", b'{"remote":1}\n')):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        written, conflicts = unpack_auto_return(ret, job, baseline, is_git=False, warn_stream=io.StringIO())
        self.assertEqual(written, ["out.jsonl"])
        self.assertEqual((job / "out.jsonl").read_bytes(), b"{}\n")
        self.assertEqual(conflicts, ["runs/last.json.colab"])

    def test_seed_snapshot_job(self) -> None:
        from fleet.colab_auto import prepare_auto_bundle

        # hel-job runs batch jobs in ~/remote-run/seed/<project>: snapshots without git history.
        seed = self.home / "remote-run" / "seed" / "proj-abc123"
        seed.mkdir(parents=True)
        _write(seed, "run.py", "print(1)\n")
        _write(seed, "node_modules/x.js", "x\n")
        ok, why, _ = self._classify(["python3", "run.py"], seed)
        self.assertTrue(ok, why)
        bundle = prepare_auto_bundle(seed, self.cfg, command=["python3", "run.py"], home=self.home)
        try:
            self.assertEqual((bundle.kind, bundle.files), ("state", ["run.py"]))
        finally:
            bundle.cleanup()
        # Deeper than a direct child is not a job root.
        (seed / "sub").mkdir()
        ok, why, _ = self._classify(["python3", "run.py"], seed / "sub")
        self.assertFalse(ok)
        # A stray credential stops the job, as for a state directory.
        _write(seed, ".env", "TOKEN=x\n")
        ok, why, _ = self._classify(["python3", "run.py"], seed)
        self.assertFalse(ok)
        self.assertIn("secret", why)

    def test_state_directory_refusals(self) -> None:
        from fleet.colab_auto import prepare_auto_bundle

        job = self._state_job()
        cmd = ["python3", "surrogate.py"]
        self.assertTrue(self._classify(cmd, job)[0])

        # Over the bundle cap.
        (job / "blob.bin").write_bytes(b"x" * 4096)
        small = ColabConfig(state_dir=self.base / "colab-state", auto_enabled=True, auto_max_bundle_mb=0.001)
        ok, why, _ = self._classify(cmd, job, cfg=small)
        (job / "blob.bin").unlink()
        self.assertFalse(ok)
        self.assertIn("cap", why)

        # One rule at a time, each removing itself before the next.
        refusals = (
            (".env", "TOKEN=1\n", "secret file"),
            ("patient_records.csv", "a\n", "private-data"),
            (".colab-deny", "", ".colab-deny"),
        )
        for rel, text, expected in refusals:
            with self.subTest(file=rel):
                path = _write(job, rel, text)
                ok, why, _ = self._classify(cmd, job)
                path.unlink()
                self.assertFalse(ok)
                self.assertIn(expected, why)
        (job / "peer_review").mkdir()
        _write(job, "peer_review/draft.md", "manuscript\n")
        ok, why, _ = self._classify(cmd, job)
        self.assertFalse(ok)
        self.assertIn("confidential-manuscript", why)
        (job / "peer_review" / "draft.md").unlink()
        (job / "peer_review").rmdir()

        # A configured denied root still wins.
        denied = ColabConfig(state_dir=self.base / "colab-state", auto_enabled=True, deny_roots=(str(job),))
        ok, why, _ = self._classify(cmd, job, cfg=denied)
        self.assertFalse(ok)
        self.assertIn("denied root", why)

        # A secret inside the scoped subtree: classification reads no file content, so the
        # packer refuses, before anything is uploaded, and never prints the secret.
        fake_key = "AKIA" + "1234567890ABCDEF"
        (job / "sim.py").write_text(f'K = "{fake_key}"\n')
        ok, why, _ = self._classify(["python3", "sim.py"], job)
        self.assertTrue(ok, why)
        with self.assertRaises(UploadGuardError) as ctx:
            prepare_auto_bundle(job, self.cfg, command=["python3", "sim.py"], home=self.home)
        self.assertIn("aws_access_key", str(ctx.exception))
        self.assertNotIn(fake_key, str(ctx.exception))
        (job / "sim.py").unlink()

        # The same inside a project subtree of a worktree.
        repo = self._repo("leaky", {"sims/pyproject.toml": "[project]\nname = 's'\n"})
        _write(repo, "sims/x.py", f'K = "{fake_key}"\n')
        _track(repo, "sims/x.py")
        with self.assertRaises(UploadGuardError) as ctx:
            prepare_auto_bundle(repo / "sims", self.cfg, command=["python3", "x.py"], home=self.home)
        self.assertIn("aws_access_key", str(ctx.exception))

    def test_confidential_and_medical_paths_are_refused(self) -> None:
        repo = self._repo(
            "journal",
            {
                "pyproject.toml": "[project]\nname = 'j'\n",
                "code/run.py": "print(1)\n",
                "peer_review/draft.md": "manuscript under review\n",
            },
        )
        for cwd in (repo, repo / "code"):
            with self.subTest(cwd=cwd.name):
                ok, why, _ = self._classify(["python3", "run.py"], cwd)
                self.assertFalse(ok)
                self.assertIn("confidential-manuscript", why)
                self.assertIn("peer_review", why)
        (repo / "peer_review" / "draft.md").unlink()
        (repo / "peer_review").rmdir()
        _track(repo, "peer_review/draft.md")
        self.assertTrue(self._classify(["python3", "run.py"], repo)[0])

        # Other spellings, in a subproject of their own.
        for folder in ("peer-review", "PeerReview", "sub/peer_review"):
            with self.subTest(folder=folder):
                _write(repo, f"{folder}/v2.tex", "draft\n")
                _track(repo, f"{folder}/v2.tex")
                ok, why, _ = self._classify(["python3", "run.py"], repo / "code")
                self.assertFalse(ok)
                self.assertIn("confidential-manuscript", why)
                (repo / folder / "v2.tex").unlink()
                folder_path = repo / folder
                for gone in (folder_path, folder_path.parent):
                    if gone != repo:
                        gone.rmdir()
                subprocess.run(["git", "-C", str(repo), "add", "-A", "--", folder], check=True)
        # ...and from the directory next door (same project, so the scope itself refuses it).
        (repo / "peer_review").mkdir()
        _write(repo, "peer_review/response.tex", "response\n")
        _track(repo, "peer_review/response.tex")
        ok, why, _ = self._classify(["python3", "run.py", "../peer_review/response.tex"], repo / "code")
        self.assertFalse(ok)
        self.assertIn("confidential-manuscript", why)

        # The manual allow-list refuses it too.
        with self.assertRaises(UploadGuardError) as ctx:
            resolve_upload_files(repo, ["peer_review/response.tex"])
        self.assertIn("confidential-manuscript", str(ctx.exception))

        # A medical subtree is refused from inside, by its path from the worktree root...
        lab = self._repo("lab", {"Makefile": "all:\n", "src/x.py": "print(1)\n", "medical/README.md": "cohort\n"})
        for cwd in (lab, lab / "medical"):
            with self.subTest(cwd=cwd.name):
                ok, why, _ = self._classify(["python3", "x.py"], cwd)
                self.assertFalse(ok)
                self.assertIn("medical/README.md", why)
        ok, why, _ = self._classify(["python3", "x.py", "../medical/README.md"], lab / "src")
        self.assertFalse(ok)
        self.assertIn("private-data", why)

        # ...and when the subtree is, or sits inside, its own repository, where its name is
        # no longer part of any file path below the job's own worktree root.
        nested = lab / "medical" / "study"
        _init_git_repo(nested)
        _write(nested, "lakefile.lean", "import Lake\n")
        _track(nested, "lakefile.lean")
        ok, why, _ = self._classify(["lake", "build"], nested)
        self.assertFalse(ok)
        self.assertIn("medical/", why)

    def test_state_directory_name_is_not_private_data(self) -> None:
        # Same rule as for repositories: the directory's name is not evidence, its files are.
        job = self._state_job("clinical-sim", files={"run.py": "print(1)\n"})
        ok, why, _ = self._classify(["python3", "run.py"], job)
        self.assertTrue(ok, why)
        _write(job, "cohort/patient.csv", "a\n")
        ok, why, _ = self._classify(["python3", "run.py"], job)
        self.assertFalse(ok)
        self.assertIn("private-data", why)

    def test_nice_prefix_and_virtual_environment_interpreter(self) -> None:
        # `nice -n 10 <cmd>` is <cmd>: what follows is classified in full, guards included.
        repo = self._repo("app", {"requirements.txt": "numpy\n", "x.py": "print(1)\n"})
        for cmd, tc in (
            (["nice", "-n", "10", "python3", "x.py"], {"python"}),
            (["nice", "--adjustment=10", "pytest"], {"python"}),
            (["env", "FOO=1", "nice", "-5", "pytest"], {"python"}),
        ):
            with self.subTest(cmd=cmd):
                ok, why, got = self._classify(cmd, repo)
                self.assertTrue(ok, why)
                self.assertEqual(got, tc)
        for cmd, expected in (
            (["nice", "-n", "10", "python3", "x.py", "/Volumes/x"], "forbidden"),
            (["nice", "-n", "10", "xcodebuild"], "macOS-only"),
            (["nice", "-n", "10"], "empty command"),
        ):
            with self.subTest(cmd=cmd):
                ok, why, _ = self._classify(cmd, repo)
                self.assertFalse(ok)
                self.assertIn(expected, why)

        # A virtual environment is built on this Mac; its interpreter is not on Colab.
        (repo / ".venv" / "bin").mkdir(parents=True)
        (repo / ".venv" / "bin" / "python").write_text("#!/bin/sh\n")
        for cmd in (
            [".venv/bin/python", "x.py"],
            ["./.venv/bin/python", "x.py"],
            [str(repo / ".venv" / "bin" / "python"), "x.py"],
            ["nice", str(repo / ".venv" / "bin" / "python"), "x.py"],
            ["bash", "-c", ".venv/bin/python x.py"],
        ):
            with self.subTest(cmd=cmd):
                ok, why, _ = self._classify(cmd, repo)
                self.assertFalse(ok)
                self.assertIn("virtual-environment interpreter", why)
        ok, why, _ = self._classify(["uv", "run", "x.py"], repo)
        self.assertTrue(ok, why)
        ok, why, _ = self._classify(["python3", "x.py"], repo)
        self.assertTrue(ok, why)

        job = self._state_job(files={".venv/bin/python": "#!/bin/sh\n", "x.py": "print(1)\n"})
        ok, why, _ = self._classify([str(job / ".venv" / "bin" / "python"), "x.py"], job)
        self.assertFalse(ok)
        self.assertIn("virtual-environment interpreter", why)

    def test_auto_reason_on_every_decision_row(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        work = self._repo("demo", {"main.py": "print(1)\n"})
        write_usage_cache(
            self.cfg.state_dir,
            UsageInfo(balance_cu=1500.0, rate_per_hour=0.08, active_assignments=0, raw_output=""),
        )
        on = self.base / "on.toml"
        on.write_text(
            f'[colab]\nstate_dir = "{self.cfg.state_dir}"\n[routing]\nest_min_threshold = 5.0\n'
            "[auto]\nenabled = true\n"
        )
        off = self.base / "off.toml"
        off.write_text(
            f'[colab]\nstate_dir = "{self.cfg.state_dir}"\n[routing]\nest_min_threshold = 5.0\n'
            "[auto]\nenabled = false\n"
        )
        log = self.base / "routing-decisions.jsonl"
        base_env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HEAVY_SLOT_EST_MIN": "15",
            "HEAVY_SLOT_LABEL": "demo",
            "OFFLOAD_DECISION_LOG": str(log),
        }

        def run(*extra: str) -> tuple[dict, dict]:
            before = len(log.read_text().splitlines()) if log.exists() else 0
            proc = subprocess.run(
                [str(repo_root / "bin/offload-target"), *extra],
                cwd=work,
                env=base_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(len(rows), before + 1, proc.stdout + proc.stderr)
            self.assertIn("auto_reason", rows[-1])
            return json.loads(proc.stdout) if "--json" in extra else {}, rows[-1]

        _, row = run("--config", str(on), "--json", "--", "python3", "main.py")
        self.assertTrue(row["auto_eligible"])
        self.assertEqual(row["auto_reason"], row["eligibility_reason"])
        self.assertTrue(row["auto_reason"].startswith("eligible (python)"))

        _, row = run("--config", str(on), "--", "xcodebuild", "-scheme", "X")
        self.assertEqual(row["auto_reason"], "macOS-only tool: xcodebuild")

        # A call that names no command used to log an ineligible row with no reason at all.
        _, row = run("--config", str(on))
        self.assertFalse(row["auto_eligible"])
        self.assertEqual(row["auto_reason"], "no command passed to offload-target; nothing to classify")

        out, row = run("--config", str(on), "--json", "--colab-ok", "--", "xcodebuild")
        self.assertTrue(row["colab_ok"])
        self.assertIn("explicit opt-in", row["auto_reason"])
        self.assertIn("explicit opt-in", out["auto_reason"])
        self.assertFalse(row["auto_eligible"])
        self.assertIn("macOS-only", row["auto_reason"])

        # An opted-in, guarded Lean command can use the same spare VM as
        # the identical automatic command, but only with the switch on.
        for config, expected in ((on, True), (off, False)):
            _, row = run("--config", str(config), "--colab-ok", "--", "lake", "build", "Demo")
            self.assertTrue(row["colab_ok"])
            self.assertEqual(row["auto_eligible"], expected)
            self.assertIn("explicit opt-in", row["auto_reason"])
        outside = self.base / "outside.lean"
        outside.write_text("#check Nat\n")
        _, row = run("--config", str(on), "--colab-ok", "--", "lean", str(outside))
        self.assertFalse(row["auto_eligible"])


        _, row = run("--config", str(off), "--", "python3", "main.py")
        self.assertIn("disabled in colab.toml", row["auto_reason"])

        # A caller that supplies no reason still gets the key, so every row can be grouped.
        append_routing_decision(
            log, decide_route(RoutingInputs(), RoutingConfig()), RoutingInputs(), RoutingConfig()
        )
        self.assertIsNone(json.loads(log.read_text().splitlines()[-1])["auto_reason"])

    def test_guard_refusal_before_upload_lets_the_job_run_locally(self) -> None:
        """A packer refusal exits 76 for ``auto``, which heavy-slot reads as "run it here"."""
        repo_root = Path(__file__).resolve().parent.parent
        job = self._state_job(files={"sim.py": f'K = "{"AKIA" + "1234567890ABCDEF"}"\n'})
        fake_bin = self.base / "bin"
        fake_bin.mkdir()
        calls_log = self.base / "colab_calls.txt"
        fake_colab = fake_bin / "colab"
        fake_colab.write_text("#!/bin/sh\necho called >> " + str(calls_log) + "\nexit 0\n")
        os.chmod(fake_colab, 0o755)
        env = dict(
            os.environ,
            HOME=str(self.home),
            PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
            COLAB_RUN_STATE_DIR=str(self.base / "colab-state"),
            COLAB_CLI=str(fake_colab),
        )
        env.pop("HEAVY_SLOT_LOCAL", None)
        env.pop("REMOTE_RUN", None)

        r = subprocess.run(
            [str(repo_root / "bin/colab-run"), "auto", "--", "python3", "sim.py"],
            cwd=job,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(r.returncode, 76, r.stdout + r.stderr)
        self.assertIn("aws_access_key", r.stderr)
        self.assertFalse(calls_log.exists(), "no Colab call is made when the bundle is refused")

        # Other subcommands keep exit 2 for a guard refusal.
        r2 = subprocess.run(
            [str(repo_root / "bin/colab-run"), "run", "--dry-run", "--floor", "0", "--allow", "sim.py", "--", "python3", "sim.py"],
            cwd=job,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(r2.returncode, 2, r2.stdout + r2.stderr)

    def test_replay_tool_counts_held_jobs_by_reason(self) -> None:
        import sys

        repo_root = Path(__file__).resolve().parent.parent
        work = self._repo("demo", {"main.py": "print(1)\n"})
        held = {"triggers": ["on_battery"], "colab_ok": False, "colab_available": True, "auto_eligible": False}
        rows = [
            held,  # busy, Colab available, not eligible, no reason on the row
            held,
            {
                "triggers": ["on_battery"], "colab_ok": True, "colab_available": True,
                "auto_eligible": True, "auto_reason": "eligible (python); scope: .", "target": "colab",
            },
            {  # idle: not held
                "triggers": [], "queue_waiting": 0, "queue_threshold": 2, "colab_ok": False,
                "colab_available": True, "auto_reason": "tool 'git' is not in the Colab-eligible allow list",
            },
            {  # queued: held
                "triggers": [], "queue_waiting": 3, "queue_threshold": 2, "colab_ok": False,
                "colab_available": True, "auto_reason": "macOS-only tool: open",
            },
            {  # Colab unavailable: not held
                "triggers": ["on_battery"], "colab_ok": False, "colab_available": False,
                "auto_reason": "macOS-only tool: open",
            },
        ]
        log = self.base / "routing-decisions.jsonl"
        log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        cfg = self.base / "colab.toml"
        cfg.write_text("[auto]\nenabled = true\n")
        env = dict(self.env, COLAB_RUN_CONFIG=str(cfg), PATH=os.environ.get("PATH", "/usr/bin:/bin"))

        def run(*extra: str):
            return subprocess.run(
                [sys.executable, str(repo_root / "tools/colab-eligibility-replay"), *extra],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )

        r = run(
            "--log", str(log), "--probe", f"{work}::python3 main.py", "--before", "HEAD", "--anon"
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("routed to colab: 1", r.stdout)
        self.assertIn("busy or queued, colab_available, not eligible: 3", r.stdout)
        self.assertIn("not logged", r.stdout)
        self.assertIn("macOS-only tool", r.stdout)
        self.assertIn("before: ", r.stdout)
        self.assertIn("after : eligible: eligible", r.stdout)  # anonymised: the family only
        self.assertNotIn(str(self.home), r.stdout)  # --anon and ~ keep paths out

        # Without --anon the probe's own reason and directory are shown.
        r_plain = run("--log", str(log), "--probe", f"{work}::python3 main.py")
        self.assertIn("after : eligible: eligible (python)", r_plain.stdout)
        self.assertIn("~/Projects/demo :: python3 main.py", r_plain.stdout)

        r_raw = run("--log", str(log), "--raw")
        self.assertIn("macOS-only tool: open", r_raw.stdout)

        r_json = run("--log", str(log), "--json", "--probe", f"{work}::python3 main.py")
        report = json.loads(r_json.stdout)
        self.assertEqual(report["busy_queued_not_eligible"], 3)
        self.assertEqual(report["by_reason"]["macOS-only tool"], 1)
        self.assertEqual(sum(report["by_reason"].values()), 3)
        self.assertTrue(report["probes"][0]["after"]["eligible"])


class TestColabAutoBundleAndReturn(unittest.TestCase):
    """Tests for ``colab-run auto`` bundling, bootstrap, return-path conflict safety, and fake CLI run."""

    def test_return_refuses_git_dir_in_any_case_and_strips_remote_exec_bit(self) -> None:
        import io
        import tarfile as _tf

        from fleet.colab_auto import unpack_auto_return

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "crate"
            _init_git_repo(repo)
            tar_path = Path(td) / "ret.tar.gz"
            with _tf.open(tar_path, "w:gz") as tf:
                for name, mode in (
                    (".GIT/hooks/pre-commit", 0o755),
                    (".git/hooks/post-checkout", 0o755),
                    ("sub/.Git/config", 0o644),
                    (".g\u200bit/hooks/pre-push", 0o755),
                    (".gi\u0301t/x", 0o644),
                    ("\uff0egit/hooks/x", 0o644),
                    ("results/run.sh", 0o755),
                ):
                    data = b"#!/bin/sh\necho pwned\n"
                    info = _tf.TarInfo(name)
                    info.size = len(data)
                    info.mode = mode
                    tf.addfile(info, io.BytesIO(data))
            # A symlinked directory pointing into .git must not be written through.
            (repo / "trap").symlink_to(repo / ".git" / "hooks")
            with _tf.open(tar_path, "r:gz") as src:
                members = [(m, src.extractfile(m).read()) for m in src.getmembers() if m.isfile()]
            with _tf.open(tar_path, "w:gz") as tf:
                for m, data in members:
                    tf.addfile(m, io.BytesIO(data))
                for name in ("trap/pre-commit", "trap/sub/x"):
                    data = b"#!/bin/sh\necho pwned\n"
                    info = _tf.TarInfo(name)
                    info.size = len(data)
                    info.mode = 0o755
                    tf.addfile(info, io.BytesIO(data))
            written, _ = unpack_auto_return(tar_path, repo, {}, is_git=True, warn_stream=io.StringIO())
            self.assertEqual(written, ["results/run.sh"])
            self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())
            self.assertFalse((repo / ".git" / "hooks" / "sub").exists())
            self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())
            self.assertFalse((repo / ".git" / "hooks" / "post-checkout").exists())
            self.assertFalse(os.access(repo / "results" / "run.sh", os.X_OK))

    def test_auto_bundle_git_excludes_ignored_and_secrets_and_preserves_subdir(self) -> None:
        from fleet.colab_auto import prepare_auto_bundle

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "crate"
            _init_git_repo(repo)
            (repo / ".gitignore").write_text("target/\n*.log\n")
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n')
            (repo / "sub").mkdir()
            (repo / "sub" / "main.rs").write_text("fn main() {}\n")
            (repo / "target").mkdir()
            (repo / "target" / "artifact").write_bytes(b"\x00" * 100)
            (repo / "debug.log").write_text("ignored\n")
            (repo / ".env").write_text("SECRET=1\n")  # unignored secret file must be stripped
            (repo / "untracked.txt").write_text("keep me\n")
            subprocess.run(["git", "-C", str(repo), "add", ".gitignore", "Cargo.toml", "sub/main.rs", ".env"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            cfg = ColabConfig(state_dir=Path(td) / "state")
            bundle = prepare_auto_bundle(repo / "sub", cfg)
            try:
                self.assertEqual(bundle.sub_rel, "sub")
                self.assertIn("Cargo.toml", bundle.files)
                self.assertIn("sub/main.rs", bundle.files)
                # Untracked files are never uploaded (security review, 2 Dec 2026).
                self.assertNotIn("untracked.txt", bundle.files)
                self.assertNotIn("target/artifact", bundle.files)
                self.assertNotIn("debug.log", bundle.files)
                self.assertNotIn(".env", bundle.files)
                self.assertIn(".env", bundle.excluded_files)
                self.assertIn("Cargo.toml", bundle.pre_manifest)
                self.assertEqual(len(bundle.pre_manifest["Cargo.toml"]["sha256"]), 64)
            finally:
                bundle.cleanup()

            # Secret content scan still refuses embedded secrets in tracked source files.
            fake_key = "AKIA" + "1234567890ABCDEF"
            (repo / "sub" / "main.rs").write_text(f'const K: &str = "{fake_key}";\n')
            with self.assertRaises(UploadGuardError) as ctx:
                prepare_auto_bundle(repo, cfg)
            self.assertIn("aws_access_key", str(ctx.exception))
            self.assertNotIn(fake_key, str(ctx.exception))

    def test_bootstrap_detection_from_markers_and_toolchain(self) -> None:
        from fleet.colab_auto import detect_bootstrap_steps

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            (root / "Cargo.toml").write_text("[package]\nname='x'\n")
            (root / "lean-toolchain").write_text("leanprover/lean4:v4.14.0\n")
            (root / "lakefile.toml").write_text("name = 'x'\n")
            (root / "requirements.txt").write_text("numpy\n")
            (root / "package-lock.json").write_text("{}\n")
            (root / ".colab-run-setup").write_text("#!/bin/sh\necho setup\n")

            steps = detect_bootstrap_steps(root, "", {"rust", "lean", "python"})
            names = [s["name"] for s in steps]
            self.assertEqual(
                names,
                ["rustup-minimal", "elan-lean", "python-requirements", "npm-ci", "colab-run-setup"],
            )
            lean_step = next(s for s in steps if s["name"] == "elan-lean")
            self.assertIn("lean-toolchain", lean_step["script"])

            # pnpm-lock overrides npm-ci
            (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
            steps2 = detect_bootstrap_steps(root, "", {"pnpm"})
            self.assertIn("pnpm-install", [s["name"] for s in steps2])
            self.assertNotIn("npm-ci", [s["name"] for s in steps2])

    def test_return_unpack_excludes_build_and_gitignore_and_guards_local_conflicts(self) -> None:
        from fleet.colab_auto import build_file_manifest, unpack_auto_return

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _init_git_repo(repo)
            (repo / ".gitignore").write_text("*.ignored\ncache/\n")
            (repo / "keep.txt").write_text("v1\n")
            (repo / "conflict.txt").write_text("orig\n")
            subprocess.run(["git", "-C", str(repo), "add", ".gitignore", "keep.txt", "conflict.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            baseline = build_file_manifest(repo, ["keep.txt", "conflict.txt"])
            # Simulate local edit happening while Colab was running
            (repo / "conflict.txt").write_text("local edit!\n")

            # Build synthetic return tarball
            ret_tar = Path(td) / "return.tar.gz"
            payload = {
                "results/out.json": b'{"ok":true}\n',
                "keep.txt": b"v2-from-colab\n",
                "conflict.txt": b"remote-edit\n",
                "target/release/bin": b"binary",
                "node_modules/pkg/index.js": b"js",
                ".lake/build/x.olean": b"olean",
                "__pycache__/a.pyc": b"pyc",
                "dist/bundle.js": b"bundle",
                "build/out.o": b"obj",
                "skip.ignored": b"ignored",
                "pulled.ignored": b"pulled-ok",
            }
            with tarfile.open(ret_tar, "w:gz") as tf:
                for rel, data in payload.items():
                    info = tarfile.TarInfo(name=rel)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))

            warn_buf = io.StringIO()
            written, conflicts = unpack_auto_return(
                ret_tar,
                repo,
                baseline,
                is_git=True,
                pull_paths=["pulled.ignored", "target/release/bin"],
                warn_stream=warn_buf,
            )

            self.assertEqual((repo / "results/out.json").read_text(), '{"ok":true}\n')
            self.assertEqual((repo / "keep.txt").read_text(), "v2-from-colab\n")
            # Local conflict preserved and remote written to .colab
            self.assertEqual((repo / "conflict.txt").read_text(), "local edit!\n")
            self.assertEqual((repo / "conflict.txt.colab").read_text(), "remote-edit\n")
            self.assertIn("conflict.txt.colab", conflicts)
            self.assertIn("conflict.txt.colab", warn_buf.getvalue())
            # Build & ignored excluded except --pull
            self.assertFalse((repo / "node_modules/pkg/index.js").exists())
            self.assertFalse((repo / ".lake/build/x.olean").exists())
            self.assertFalse((repo / "__pycache__/a.pyc").exists())
            self.assertFalse((repo / "dist/bundle.js").exists())
            self.assertFalse((repo / "build/out.o").exists())
            self.assertFalse((repo / "skip.ignored").exists())
            self.assertEqual((repo / "pulled.ignored").read_text(), "pulled-ok")
            self.assertEqual((repo / "target/release/bin").read_bytes(), b"binary")
            self.assertIn("results/out.json", written)

    def test_auto_templates_compile_cleanly(self) -> None:
        from fleet.colab_auto import (
            AUTO_EXIT_SENTINEL,
            REMOTE_AUTO_LAUNCH_TEMPLATE,
            REMOTE_AUTO_SUPERVISOR_SRC,
            REMOTE_AUTO_WATCH_TEMPLATE,
            format_remote_auto_watch,
            pack_return_code,
        )

        compile(REMOTE_AUTO_SUPERVISOR_SRC, "<auto_sup>", "exec")
        compile(
            REMOTE_AUTO_LAUNCH_TEMPLATE.format(cfg_json="{}", sup_src=REMOTE_AUTO_SUPERVISOR_SRC),
            "<auto_launch>",
            "exec",
        )
        compile(
            format_remote_auto_watch(poll_s=2, out_dir="/content/out", watch_token="abc123"),
            "<auto_watch>",
            "exec",
        )
        compile(
            REMOTE_AUTO_WATCH_TEMPLATE.format(
                poll_s=2,
                slice_s=30,
                sentinel=AUTO_EXIT_SENTINEL,
                out_dir="/content/out",
                watch_token="abc123",
            ),
            "<auto_watch_raw>",
            "exec",
        )
        compile(
            pack_return_code(pull_paths=[], work_root="/content/work", manifest_path="/content/pre_manifest.json"),
            "<auto_pack_return>",
            "exec",
        )
        compile(
            pack_return_code(
                pull_paths=["target/bin/x"], work_root="/content/pool/work/abc", manifest_path="/content/pool/out/j/pre.json",
                cleanup=True,
            ),
            "<pool_pack_return>",
            "exec",
        )

    def test_colab_run_auto_cli_with_fake_colab_on_path(self) -> None:
        """End-to-end ``colab-run auto`` using a fake ``colab`` script on PATH."""
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            state = root / "state"
            work = root / "proj"
            _init_git_repo(work)
            (work / "sim.py").write_text("print('hi')\n")
            subprocess.run(["git", "-C", str(work), "add", "sim.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True)

            fake_bin = root / "bin"
            fake_bin.mkdir()
            calls_log = root / "colab_calls.txt"
            fake_colab = fake_bin / "colab"
            fake_colab.write_text(
                f"""#!/opt/homebrew/opt/python@3.15/bin/python3.15
import io, os, sys, tarfile
args = sys.argv[1:]
with open({str(calls_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
# strip --auth <mode>
if len(args) >= 2 and args[0] == "--auth":
    args = args[2:]
sub = args[0] if args else ""
if sub == "usage":
    print("Current balance: 1500.00 compute units\\nUsage rate: 0.08/hr\\nActive assignments: 0")
elif sub == "new":
    print("created")
elif sub == "upload":
    print("uploaded")
elif sub == "exec":
    f_idx = args.index("-f")
    code = open(args[f_idx + 1], encoding="utf-8").read()
    if "__COLAB_AUTO_EXIT_CODE__=" in code and "POLL_S =" in code:
        rc = os.environ.get("FAKE_JOB_RC", "0")
        print("hello from remote job")
        print(f"__COLAB_AUTO_EXIT_CODE__={{rc}}")
    elif "RETURN_PACKED" in code:
        print("RETURN_PACKED count=1 bytes=128")
    else:
        print("started pid=999 gpu=0")
elif sub == "download":
    dest = args[-1]
    with tarfile.open(dest, "w:gz") as tf:
        data = b'{{"answer":42}}\\n'
        info = tarfile.TarInfo(name="results/out.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    print("downloaded")
elif sub == "stop":
    print("stopped")
sys.exit(0)
"""
            )
            os.chmod(fake_colab, 0o755)

            env = dict(
                os.environ,
                HOME=str(home),
                PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                COLAB_RUN_STATE_DIR=str(state),
                COLAB_CLI=str(fake_colab),
            )
            env.pop("HEAVY_SLOT_LOCAL", None)
            env.pop("REMOTE_RUN", None)

            # 1. Successful run: streams stdout, returns results/out.json, stops session, logs ledger.
            r = subprocess.run(
                [str(repo_root / "bin/colab-run"), "auto", "--reason", "queue=2>=2", "--", "python3", "sim.py"],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("hello from remote job", r.stdout)
            self.assertEqual(json.loads((work / "results/out.json").read_text()), {"answer": 42})
            calls = calls_log.read_text()
            self.assertIn("stop -s", calls)
            ledger = load_ledger(state)
            run_ends = [row for row in ledger if row.get("event") == "run_end"]
            self.assertEqual(len(run_ends), 1)
            self.assertTrue(run_ends[0]["auto"])
            self.assertEqual(run_ends[0]["reason"], "queue=2>=2")
            self.assertGreater(run_ends[0]["bytes_uploaded"], 0)
            self.assertGreater(run_ends[0]["bytes_downloaded"], 0)

            # 2. Non-zero job exit code passes through and session is still stopped.
            env_fail = dict(env, FAKE_JOB_RC="7")
            r2 = subprocess.run(
                [str(repo_root / "bin/colab-run"), "auto", "--", "python3", "sim.py"],
                cwd=work,
                env=env_fail,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r2.returncode, 7)

            # 3. Under floor returns exit 76 (EX_COLAB_UNAVAILABLE) so heavy-slot falls back to local.
            r3 = subprocess.run(
                [str(repo_root / "bin/colab-run"), "auto", "--floor", "2000", "--", "python3", "sim.py"],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r3.returncode, 76, r3.stderr)

    def test_colab_run_auto_fresh_runtime_high_mem(self) -> None:
        """One-shot automatic CPU runtimes match the pool memory class unless overridden."""
        repo_root = Path(__file__).resolve().parent.parent
        fake_colab_src = '''#!/opt/homebrew/opt/python@3.15/bin/python3.15
import io, os, sys, tarfile
args = sys.argv[1:]
with open(os.environ["COLAB_CALLS_LOG"], "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
if len(args) >= 2 and args[0] == "--auth":
    args = args[2:]
sub = args[0] if args else ""
if sub == "usage":
    print("Current balance: 1500.00 compute units\\nUsage rate: 0.08/hr\\nActive assignments: 0")
elif sub == "new":
    print("created")
elif sub == "upload":
    print("uploaded")
elif sub == "exec":
    f_idx = args.index("-f")
    code = open(args[f_idx + 1], encoding="utf-8").read()
    if "__COLAB_AUTO_EXIT_CODE__=" in code and "POLL_S =" in code:
        print(f"__COLAB_AUTO_EXIT_CODE__={os.environ.get('FAKE_JOB_RC', '0')}")
    elif "RETURN_PACKED" in code:
        print("RETURN_PACKED count=0 bytes=0")
    else:
        print("started pid=999 gpu=0")
elif sub == "download":
    dest = args[-1]
    with tarfile.open(dest, "w:gz"):
        pass
    print("downloaded")
elif sub == "stop":
    print("stopped")
sys.exit(0)
'''

        def _run_case(
            *,
            toml_body: str = "",
            pool_high_mem: bool = True,
            cli_args: list[str] | None = None,
            expect_high_mem: bool,
        ) -> None:
            if cli_args is None:
                cli_args = []
            from fleet.colab_pool import WARM_THREADS

            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home = root / "home"
                home.mkdir()
                state = root / "state"
                work = root / "proj"
                _init_git_repo(work)
                (work / "sim.py").write_text("print('hi')\n")
                subprocess.run(["git", "-C", str(work), "add", "sim.py"], check=True)
                subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True)

                fake_bin = root / "bin"
                fake_bin.mkdir()
                calls_log = root / "colab_calls.txt"
                fake_colab = fake_bin / "colab"
                fake_colab.write_text(fake_colab_src)
                os.chmod(fake_colab, 0o755)

                cfg_path = root / "colab.toml"
                cfg_path.write_text(
                    f'[colab]\nstate_dir = "{state}"\n[pool]\nmax_size = 0\nhigh_mem = {str(pool_high_mem).lower()}\n'
                    f"[auto]\nenabled = true\n{toml_body}"
                )

                env = dict(
                    os.environ,
                    HOME=str(home),
                    PATH=f"{fake_bin}:{os.environ.get('PATH', '')}",
                    COLAB_RUN_STATE_DIR=str(state),
                    COLAB_CLI=str(fake_colab),
                    COLAB_RUN_CONFIG=str(cfg_path),
                    COLAB_CALLS_LOG=str(calls_log),
                )
                env.pop("HEAVY_SLOT_LOCAL", None)
                env.pop("REMOTE_RUN", None)

                cmd = [str(repo_root / "bin/colab-run"), "auto", *cli_args, "--", "python3", "sim.py"]
                proc = subprocess.run(
                    cmd,
                    cwd=work,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                new_lines = [ln for ln in calls_log.read_text().splitlines() if "new -s" in ln]
                self.assertEqual(len(new_lines), 1, calls_log.read_text())
                has_cli_high_mem = "--high-mem" in new_lines[0].split()
                self.assertEqual(has_cli_high_mem, expect_high_mem, new_lines[0])

                manifest_paths = list(state.glob("*/manifest.json"))
                self.assertEqual(len(manifest_paths), 1)
                manifest = json.loads(manifest_paths[0].read_text())
                self.assertTrue(manifest.get("auto"))
                self.assertEqual(manifest.get("high_mem"), expect_high_mem)

                for thread in list(WARM_THREADS):
                    thread.join(timeout=30)
                WARM_THREADS.clear()

        with self.subTest("default_cpu_matches_pool_high_mem"):
            _run_case(toml_body="", cli_args=[], expect_high_mem=True)

        with self.subTest("auto_high_mem_false"):
            _run_case(toml_body="high_mem = false\n", cli_args=[], expect_high_mem=False)

        with self.subTest("explicit_cli_high_mem"):
            _run_case(pool_high_mem=False, cli_args=["--high-mem"], expect_high_mem=True)

        with self.subTest("gpu_auto_unchanged"):
            _run_case(
                toml_body='[budget]\nallowed_gpus = ["CPU", "T4"]\n',
                cli_args=["--gpu", "T4"],
                expect_high_mem=False,
            )


class TestEstMinAndAvailabilityGuardrails(unittest.TestCase):
    def test_est_min_trigger_routes_eligible_job_to_colab(self) -> None:
        cfg = RoutingConfig(queue_threshold=3, hot_chip_c=60.0, est_min_threshold=10.0)
        short = decide_route(
            RoutingInputs(colab_ok=True, est_min=5.0, chip_c=40.0, thermal="nominal"),
            cfg,
        )
        self.assertEqual(short.target, "local")
        self.assertEqual(short.exit_code, 1)

        long_job = decide_route(
            RoutingInputs(colab_ok=True, est_min=15.0, chip_c=40.0, thermal="nominal"),
            cfg,
        )
        self.assertEqual(long_job.target, "colab")
        self.assertEqual(long_job.exit_code, 0)
        self.assertIn("est_min=15>10", long_job.triggers)

    def test_session_limit_and_auth_failure_refuse_colab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0, max_active_sessions=2)
            write_usage_cache(state, UsageInfo(balance_cu=1500.0, rate_per_hour=0.08, active_assignments=2, raw_output=""))
            ok, why = check_colab_availability(cfg, probe_live=False)
            self.assertFalse(ok)
            self.assertIn("session limit", why)

            # Auth failure on live probe
            state2 = Path(td) / "s2"
            cfg2 = ColabConfig(state_dir=state2, balance_floor_cu=600.0, daily_budget_cu=100.0)

            class AuthFailCLI(FakeColabCLI):
                def usage(self, timeout: int = 120) -> UsageInfo:
                    return UsageInfo(None, None, None, "Error: 401 unauthorized credential expired")

            ok2, why2 = check_colab_availability(cfg2, cli=AuthFailCLI(), probe_live=True)
            self.assertFalse(ok2)
            self.assertIn("auth failure", why2)

    def test_offload_target_cli_respects_auto_switch_and_est_min(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir()
            work = base / "proj"
            _init_git_repo(work)
            (work / "main.py").write_text("print(1)\n")
            subprocess.run(["git", "-C", str(work), "add", "main.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True)

            state = base / "state"
            write_usage_cache(state, UsageInfo(balance_cu=1500.0, rate_per_hour=0.08, active_assignments=0, raw_output=""))

            cfg_on = base / "on.toml"
            cfg_on.write_text(
                f'[colab]\nstate_dir = "{state}"\n[routing]\nest_min_threshold = 5.0\n[auto]\nenabled = true\n'
            )
            cfg_off = base / "off.toml"
            cfg_off.write_text(
                f'[colab]\nstate_dir = "{state}"\n[routing]\nest_min_threshold = 5.0\n[auto]\nenabled = false\n'
            )

            base_env = {
                "HOME": str(home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HEAVY_SLOT_EST_MIN": "15",
            }
            r_on = subprocess.run(
                [str(repo_root / "bin/offload-target"), "--no-log", "--json", "--config", str(cfg_on), "--", "python3", "main.py"],
                cwd=work,
                env=base_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r_on.returncode, 0, r_on.stdout + r_on.stderr)
            d_on = json.loads(r_on.stdout)
            self.assertEqual(d_on["target"], "colab")
            self.assertTrue(d_on["colab_ok"])
            self.assertTrue(d_on["auto_eligible"])

            r_off = subprocess.run(
                [str(repo_root / "bin/offload-target"), "--no-log", "--json", "--config", str(cfg_off), "--", "python3", "main.py"],
                cwd=work,
                env=base_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            d_off = json.loads(r_off.stdout)
            self.assertNotEqual(d_off["target"], "colab")
            self.assertFalse(d_off["colab_ok"])
            self.assertFalse(d_off["auto_eligible"])


class TestColabRobustness(unittest.TestCase):
    """Tests for visible liveness, status deadline, ps, safe stop, durable checkpoints, and worker preambles."""

    def _make_source(self, root: Path) -> Path:
        src = root / "work"
        src.mkdir(parents=True, exist_ok=True)
        (src / "train.py").write_text("print('training')\n", encoding="utf-8")
        return src

    def test_launch_template_forces_unbuffered_python(self) -> None:
        from fleet.colab import REMOTE_LAUNCH_TEMPLATE

        rendered = REMOTE_LAUNCH_TEMPLATE.format(
            job_id="unbuf-1",
            cmd=["python", "train.py"],
            requirements_file=None,
            pip_packages=[],
            drive_checkpoint_dir=None,
            drive_out_dir=None,
            force_resume=False,
        )
        compile(rendered, "<launch_unbuf>", "exec")
        self.assertIn('env["PYTHONUNBUFFERED"] = "1"', rendered)
        self.assertIn('child_env["PYTHONUNBUFFERED"] = "1"', rendered)

    def test_watch_emits_5min_heartbeat_even_when_job_is_quiet(self) -> None:
        from fleet.colab import HEARTBEAT_PREFIX, WATCH_POLL_ALIVE, load_heartbeat

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = self._make_source(root)
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)
            fake = FakeColabCLI(balances=[2400.0, 2398.75, 2397.5])
            probe_1 = {
                "alive": True,
                "gpu_util": 88.0,
                "gpu_mem": "12000",
                "newest_out": {"path": "model.pt", "size": 4096, "mtime": "2026-12-07T06:15:00Z", "mtime_epoch": 1765088100.0},
                "newest_ckpt": {"path": "epoch2.pt", "size": 8192, "mtime": "2026-12-07T06:14:00Z", "mtime_epoch": 1765088040.0},
                "log_mtime_epoch": 1765088000.0,
                "last_log": "epoch 2 loss=0.31",
                "remote_now_epoch": 1765088120.0,
                "exit_code": None,
            }
            fake.watch_responses = [
                # Poll 1: quiet (no stdout), alive; clock advances to +120s (< 300s) -> no heartbeat yet
                CmdResult(0, f"{HEARTBEAT_PREFIX}{json.dumps(probe_1)}\n{WATCH_POLL_ALIVE}\n", ""),
                # Poll 2: still quiet, alive; clock advances to +305s (>= 300s) -> heartbeat emitted!
                CmdResult(0, f"{HEARTBEAT_PREFIX}{json.dumps(probe_1)}\n{WATCH_POLL_ALIVE}\n", ""),
                # Poll 3: finishes with streamed output
                CmdResult(0, "final accuracy=0.95\nJOB FINISHED exit_code=0\n", ""),
            ]

            spec = JobSpec(
                job_id="quiet-l4",
                command=["python", "train.py"],
                source_dir=src,
                allow_paths=["train.py"],
                gpu="L4",
                use_drive=True,
                poll_interval_s=30,
                heartbeat_interval_s=300,
            )
            submit_job(spec, cfg, fake)

            # Initial monotonic is 1000.0; poll 1 checks 1120.0 (< 300s, no hb);
            # poll 2 checks 1305.0 (>= 300s, emits heartbeat).
            clock_steps = iter([1000.0, 1120.0, 1305.0, 1360.0])
            buf = io.StringIO()
            finished, rc = watch_job(
                "quiet-l4",
                cfg,
                fake,
                stream=buf,
                sleep_fn=lambda _s: None,
                monotonic_fn=lambda: next(clock_steps, 1400.0),
            )
            self.assertTrue(finished)
            self.assertEqual(rc, 0)
            output = buf.getvalue()
            self.assertIn("heartbeat job=quiet-l4", output)
            self.assertIn("elapsed=", output)
            self.assertIn("alive=yes", output)
            self.assertIn("gpu_util=88%", output)
            self.assertIn("cu_spent=1.2500", output)
            self.assertIn("newest_out=model.pt(4096B,2026-12-07T06:15:00Z)", output)
            self.assertIn("newest_ckpt=epoch2.pt(8192B,2026-12-07T06:14:00Z)", output)
            self.assertIn('last_log="epoch 2 loss=0.31"', output)
            self.assertIn("final accuracy=0.95", output)
            # Raw protocol lines must not leak into user log
            self.assertNotIn(HEARTBEAT_PREFIX, output)
            self.assertNotIn(WATCH_POLL_ALIVE, output)
            hb = load_heartbeat(state, "quiet-l4")
            self.assertIsNotNone(hb)
            assert hb is not None
            self.assertEqual(hb["gpu_util"], 88.0)

    def test_watch_probe_timeout_reports_unknown_liveness(self) -> None:
        from fleet.colab import HEARTBEAT_PREFIX, WATCH_POLL_ALIVE, load_heartbeat

        with tempfile.TemporaryDirectory() as td:
            cfg = ColabConfig(state_dir=Path(td))
            fake = FakeColabCLI()
            fake.watch_responses = [
                CmdResult(0, f'{HEARTBEAT_PREFIX}{{"alive":true,"gpu_util":88}}\n{WATCH_POLL_ALIVE}\n', ""),
                CmdResult(124, "", "", timed_out=True),
                CmdResult(0, "JOB FINISHED exit_code=0\n", ""),
            ]
            save_manifest(cfg.state_dir, "quiet", {"session": "quiet", "status": "running"})
            clock = iter([1000.0, 1120.0, 1305.0])
            seen = []
            buf = io.StringIO()
            finished, rc = watch_job(
                "quiet", cfg, fake, stream=buf, heartbeat_interval_s=300,
                sleep_fn=lambda _s: seen.append(load_heartbeat(cfg.state_dir, "quiet")),
                monotonic_fn=lambda: next(clock),
            )

            self.assertEqual((finished, rc), (True, 0))
            self.assertIn("alive=unknown gpu_util=n/a", buf.getvalue())
            self.assertNotIn("alive=yes", buf.getvalue())
            self.assertEqual(len(seen), 1)
            self.assertIs(seen[0]["alive"], True)
            self.assertEqual(load_heartbeat(cfg.state_dir, "quiet"), seen[0])

    def test_fetch_pack_timeout_downloads_outputs_and_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = ColabConfig(state_dir=Path(td))
            fake = FakeColabCLI()
            fake.pack_response = CmdResult(124, "", "", timed_out=True)
            drive_dir = "/content/drive/example/checkpoints"
            fake.ls_entries = {
                "/content": ["work/", "out/", "out.tar.gz", "checkpoints/", "drive/"],
                "/content/out": ["station/", ".meta.json", "child_pid", "exit_code", "pid", "run.log"],
                "/content/out/station": [".watch_offset", "deep/", "empty/"],
                "/content/out/station/deep": ["measurements.csv"],
                "/content/out/station/empty": [],
                "/content/checkpoints": ["step.pt"],
                drive_dir: ["drive.pt"],
            }
            expected = {
                "out/.meta.json": b"{}",
                "out/exit_code": b"7\n",
                "out/pid": b"1234",
                "out/run.log": b"completed\n",
                "out/station/deep/measurements.csv": b"x,y\n1,2\n",
                "checkpoints/step.pt": b"local checkpoint",
                "drive_checkpoints/drive.pt": b"durable checkpoint",
            }
            fake.remote_files = {
                f"/content/{name}": data for name, data in expected.items()
                if not name.startswith("drive_checkpoints/")
            }
            fake.remote_files[f"{drive_dir}/drive.pt"] = expected["drive_checkpoints/drive.pt"]
            save_manifest(cfg.state_dir, "station", {"session": "station", "drive_checkpoint_dir": drive_dir})

            dest = fetch_job("station", cfg, fake)

            self.assertEqual(dest, cfg.state_dir / "station/out")
            self.assertTrue((dest / "station/empty").is_dir())
            self.assertEqual(
                {str(path.relative_to(dest.parent)): path.read_bytes()
                 for path in dest.parent.rglob("*") if path.is_file() and path.name != "manifest.json"},
                expected,
            )
            self.assertEqual(
                {args[-1] for args in fake.calls if args[0] == "download"}, set(fake.remote_files),
            )
            manifest = load_manifest(cfg.state_dir, "station")
            self.assertEqual(manifest["fetch_method"], "ls-download")
            self.assertEqual(manifest["fetched_exit_code"], 7)
            self.assertEqual(manifest["exit_code"], 7)

            # A previous snapshot's exit marker must never count as freshly downloaded.
            fake.ls_entries["/content/out"].remove("exit_code")
            fetch_job("station", cfg, fake)
            self.assertIsNone(load_manifest(cfg.state_dir, "station")["fetched_exit_code"])

    def test_fetch_listing_refuses_traversal_and_absolute_names(self) -> None:
        for name in ("../", "../manifest.json", "/tmp/escape"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                cfg = ColabConfig(state_dir=Path(td))
                fake = FakeColabCLI()
                fake.pack_response = CmdResult(1, "", "kernel unavailable")
                fake.ls_entries = {"/content": ["out/"], "/content/out": [name]}
                save_manifest(cfg.state_dir, "station", {"session": "station"})

                with self.assertRaisesRegex(ColabError, "unsafe output path"):
                    fetch_job("station", cfg, fake)

                self.assertEqual(load_manifest(cfg.state_dir, "station"), {"session": "station"})
                self.assertFalse(any(args[0] == "download" for args in fake.calls))

    def test_watch_fetch_every_snapshots_outputs_while_running(self) -> None:
        from unittest import mock

        from fleet.colab import WATCH_POLL_ALIVE

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = self._make_source(root)
            cfg = ColabConfig(state_dir=root / "state", balance_floor_cu=600.0, daily_budget_cu=100.0)
            fake = FakeColabCLI(balances=[2400.0, 2399.0, 2398.0])
            fake.watch_responses = [
                CmdResult(0, f"{WATCH_POLL_ALIVE}\n", ""),  # +120 s: under the interval, no snapshot
                CmdResult(0, f"{WATCH_POLL_ALIVE}\n", ""),  # +605 s: snapshot, which fails; the job goes on
                CmdResult(124, "", "", timed_out=True),  # +1210 s: second snapshot succeeds despite poll timeout
                CmdResult(0, "JOB FINISHED exit_code=0\n", ""),
            ]
            spec = JobSpec(job_id="snap-t4", command=["python", "run.py"], source_dir=src,
                           allow_paths=["train.py"], gpu="T4", use_drive=False, poll_interval_s=30)
            submit_job(spec, cfg, fake)
            clock = iter([1000.0, 1120.0, 1605.0, 2210.0, 2300.0])
            buf = io.StringIO()
            with (mock.patch("fleet.colab.fetch_job", side_effect=[ColabError("pack failed"), root / "out"]) as fj,
                  mock.patch("fleet.colab.Path.home", return_value=root)):
                finished, rc = watch_job("snap-t4", cfg, fake, stream=buf, heartbeat_interval_s=0,
                                         fetch_every_s=600, sleep_fn=lambda _s: None,
                                         monotonic_fn=lambda: next(clock, 2400.0))
            self.assertTrue(finished)
            self.assertEqual(rc, 0)
            self.assertEqual(fj.call_args_list, [mock.call("snap-t4", cfg, fake, pack_timeout_s=60)] * 2)
            self.assertIn("snapshot failed (job keeps running): pack failed", buf.getvalue())
            self.assertIn(f"snapshot of outputs saved to {root / 'out'}", buf.getvalue())

    def test_status_hard_deadline_times_out_prints_partial_and_exits_nonzero(self) -> None:
        import time as _time
        from fleet.colab import format_status_result, save_heartbeat, status_job

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = self._make_source(root)
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)

            class HangingStatusCLI(FakeColabCLI):
                def exec_code(self, session: str, code: str, timeout: int = 600) -> CmdResult:
                    if "state=running" in code:
                        _time.sleep(3.0)
                        return CmdResult(0, "state=running\n", "")
                    return super().exec_code(session, code, timeout=timeout)

            fake = HangingStatusCLI(balances=[2400.0, 2399.0])
            spec = JobSpec(job_id="hang-job", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"])
            submit_job(spec, cfg, fake)
            save_heartbeat(
                state,
                "hang-job",
                {
                    "observed_at": "2026-12-07T06:15:00+00:00",
                    "alive": True,
                    "gpu_util": 75.0,
                    "last_log": "step 42",
                },
            )

            t0 = _time.monotonic()
            st = status_job("hang-job", cfg, fake, timeout_s=0.3)
            elapsed = _time.monotonic() - t0
            self.assertLess(elapsed, 1.5, "status_job must honour hard wall-clock deadline")
            self.assertTrue(st.timed_out)
            rendered = format_status_result(st)
            self.assertIn("job=hang-job", rendered)
            self.assertIn("last_heartbeat=2026-12-07T06:15:00+00:00", rendered)
            self.assertIn("balance=2399.0 CU", rendered)
            self.assertIn("status timed out", rendered)

            # Verify CLI exits nonzero on timeout using a fake colab script that sleeps on exec
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_colab = fake_bin / "colab"
            fake_colab.write_text(
                """#!/opt/homebrew/opt/python@3.15/bin/python3.15
import sys, time
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "--auth":
    args = args[2:]
sub = args[0] if args else ""
if sub == "usage":
    print("Current balance: 2399.00 compute units\\nUsage rate: 0.08/hr\\nActive assignments: 1")
elif sub == "exec":
    time.sleep(5)
sys.exit(0)
""",
                encoding="utf-8",
            )
            os.chmod(fake_colab, 0o755)
            repo_root = Path(__file__).resolve().parent.parent
            env = dict(os.environ, COLAB_RUN_STATE_DIR=str(state), COLAB_CLI=str(fake_colab))
            r = subprocess.run(
                [str(repo_root / "bin/colab-run"), "status", "--timeout", "0.4", "hang-job"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("status timed out", r.stdout)
            self.assertIn("job=hang-job", r.stdout)

    def test_ps_lists_live_sessions_in_one_fast_table_and_handles_timeouts(self) -> None:
        import time as _time
        from fleet.colab import PROBE_PREFIX, format_ps_table, parse_sessions_output, ps_sessions

        raw_sessions = (
            "[colab] A new version of Colab CLI is available: 0.8.1\n"
            "[train-l4] m-s-abc | Hardware: L4 | Shape: STANDARD | Variant: GPU\n"
            "[idle-cpu] m-s-def | Hardware: NONE | Shape: STANDARD | Variant: DEFAULT\n"
        )
        parsed = parse_sessions_output(raw_sessions)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["session"], "train-l4")
        self.assertEqual(parsed[0]["gpu"], "L4")
        self.assertEqual(parsed[1]["gpu"], "CPU")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = self._make_source(root)
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)
            now_ep = _time.time()

            class PsCLI(FakeColabCLI):
                def __init__(self, slow_session: str | None = None) -> None:
                    super().__init__(balances=[2400.0, 2400.0, 2397.5])
                    self.slow_session = slow_session

                def sessions(self, timeout: int | float = 15) -> CmdResult:
                    self.calls.append(("sessions",))
                    return CmdResult(0, raw_sessions, "")

                def exec_code(self, session: str, code: str, timeout: int = 600) -> CmdResult:
                    if PROBE_PREFIX in code:
                        if session == self.slow_session:
                            _time.sleep(3.0)
                        if session == "train-l4":
                            payload = {
                                "alive": True,
                                "gpu_util": 92.0,
                                "log_mtime_epoch": now_ep - 20.0,
                                "remote_now_epoch": now_ep,
                            }
                        else:
                            payload = {
                                "alive": True,
                                "gpu_util": 0.0,
                                "log_mtime_epoch": now_ep - 1800.0,
                                "remote_now_epoch": now_ep,
                            }
                        return CmdResult(0, f"{PROBE_PREFIX}{json.dumps(payload)}\n", "")
                    return super().exec_code(session, code, timeout=timeout)

            cli = PsCLI()
            submit_job(
                JobSpec(job_id="train-l4", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"], gpu="L4", use_drive=True),
                cfg,
                cli,
            )
            submit_job(
                JobSpec(job_id="idle-cpu", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"], gpu="CPU"),
                cfg,
                cli,
            )

            rows, timed_out = ps_sessions(cfg, cli, timeout_s=5.0)
            self.assertFalse(timed_out)
            self.assertEqual(len(rows), 2)
            by_id = {r["job_id"]: r for r in rows}
            self.assertEqual(by_id["train-l4"]["gpu"], "L4")
            self.assertEqual(by_id["train-l4"]["state"], "alive/progressing")
            self.assertEqual(by_id["train-l4"]["cu_spent"], 2.5)
            self.assertEqual(by_id["idle-cpu"]["state"], "alive/quiet")

            table = format_ps_table(rows, timed_out=timed_out)
            self.assertIn("JOB", table)
            self.assertIn("GPU", table)
            self.assertIn("ELAPSED", table)
            self.assertIn("CU_SPENT", table)
            self.assertIn("STATE", table)
            self.assertIn("train-l4", table)
            self.assertIn("alive/progressing", table)
            self.assertIn("idle-cpu", table)
            self.assertIn("alive/quiet", table)

            # One slow session must not block ps beyond deadline
            slow_cli = PsCLI(slow_session="idle-cpu")
            t0 = _time.monotonic()
            rows2, timed_out2 = ps_sessions(cfg, slow_cli, timeout_s=0.4)
            self.assertLess(_time.monotonic() - t0, 1.5)
            self.assertTrue(timed_out2)
            by_id2 = {r["job_id"]: r for r in rows2}
            self.assertEqual(by_id2["train-l4"]["state"], "alive/progressing")
            self.assertEqual(by_id2["idle-cpu"]["state"], "timeout")

    def test_safe_stop_refuses_live_progressing_without_kill_and_fetches_before_kill(self) -> None:
        import time as _time
        from fleet.colab import JobActiveError, PROBE_PREFIX, save_heartbeat

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = self._make_source(root)
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0, max_runtimes=3)
            now_ep = _time.time()

            class ProbeCLI(FakeColabCLI):
                def __init__(self, probe_payload: dict[str, object] | None, *, hang_probe: bool = False) -> None:
                    super().__init__(balances=[2400.0, 2395.0, 2390.0])
                    self.probe_payload = probe_payload
                    self.hang_probe = hang_probe
                    self.download_payload = {
                        "out/run.log": b"epoch 5\n",
                        "out/model.pt": b"weights",
                        "checkpoints/step500.pt": b"ckpt-data",
                    }

                def exec_code(self, session: str, code: str, timeout: int = 600) -> CmdResult:
                    if PROBE_PREFIX in code:
                        self.calls.append(("exec_probe", session))
                        if self.hang_probe:
                            _time.sleep(2.0)
                            return CmdResult(124, "", "timeout", timed_out=True)
                        if self.probe_payload is None:
                            return CmdResult(0, "ok\n", "")
                        return CmdResult(0, f"{PROBE_PREFIX}{json.dumps(self.probe_payload)}\n", "")
                    return super().exec_code(session, code, timeout=timeout)

            # Case 1: progressing via recent output mtime (even with GPU util 0%) -> refused
            cli_mtime = ProbeCLI(
                {
                    "alive": True,
                    "gpu_util": 0.0,
                    "newest_out": {"path": "model.pt", "size": 100, "mtime": "2026-12-07T06:00:00Z", "mtime_epoch": now_ep - 60.0},
                    "remote_now_epoch": now_ep,
                }
            )
            submit_job(JobSpec(job_id="active-mtime", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"]), cfg, cli_mtime)
            with self.assertRaises(JobActiveError) as ctx1:
                stop_job("active-mtime", cfg, cli_mtime)
            self.assertIn("--kill", str(ctx1.exception))
            self.assertNotIn(("stop", "active-mtime"), cli_mtime.calls)

            # Case 2: progressing via GPU util > 10% (even with old log mtime) -> refused
            cli_gpu = ProbeCLI(
                {
                    "alive": True,
                    "gpu_util": 65.0,
                    "log_mtime_epoch": now_ep - 3600.0,
                    "remote_now_epoch": now_ep,
                }
            )
            submit_job(JobSpec(job_id="active-gpu", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"], gpu="L4", use_drive=True), cfg, cli_gpu)
            with self.assertRaises(JobActiveError) as ctx2:
                stop_job("active-gpu", cfg, cli_gpu)
            self.assertIn("gpu=65%", str(ctx2.exception))
            self.assertNotIn(("stop", "active-gpu"), cli_gpu.calls)

            # Case 3: probe times out, but recent local heartbeat shows live progressing -> refused
            cli_hb = ProbeCLI(None, hang_probe=True)
            submit_job(JobSpec(job_id="active-hb", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"]), cfg, cli_hb)
            save_heartbeat(
                state,
                "active-hb",
                {
                    "observed_at": "2026-12-07T06:10:00+00:00",
                    "observed_epoch": now_ep - 60.0,
                    "alive": True,
                    "gpu_util": 80.0,
                    "remote_now_epoch": now_ep - 60.0,
                },
            )
            with self.assertRaises(JobActiveError):
                stop_job("active-hb", cfg, cli_hb, probe_timeout_s=0.2)
            self.assertNotIn(("stop", "active-hb"), cli_hb.calls)

            # Case 4: with --kill -> fetches /content/out AND checkpoints BEFORE calling stop, then records CU
            info = stop_job("active-gpu", cfg, cli_gpu, kill=True)
            self.assertTrue(info["fetched_before_stop"])
            self.assertGreater(info["cu_spent"], 0.0)
            dl_idx = cli_gpu.calls.index(("download", "-s", "active-gpu", "/content/out.tar.gz"))
            stop_idx = cli_gpu.calls.index(("stop", "active-gpu"))
            self.assertLess(dl_idx, stop_idx, "outputs & checkpoints must be fetched BEFORE stopping runtime")
            self.assertEqual((state / "active-gpu" / "out" / "model.pt").read_bytes(), b"weights")
            self.assertEqual((state / "active-gpu" / "checkpoints" / "step500.pt").read_bytes(), b"ckpt-data")
            stop_rows = [r for r in load_ledger(state) if r.get("event") == "stop" and r.get("job") == "active-gpu"]
            self.assertEqual(len(stop_rows), 1)
            self.assertTrue(stop_rows[0]["fetched_before_stop"])
            self.assertTrue(stop_rows[0]["killed"])

            # Case 5: idle job (not progressing for > 15m and GPU <= 10%) stops without --kill, even if fetch fails
            class FailingFetchIdleCLI(ProbeCLI):
                def download(self, session: str, remote_path: str, local_path: str, timeout: int = 1800) -> CmdResult:
                    self.calls.append(("download", "-s", session, remote_path))
                    return CmdResult(1, "", "network error")

            cli_idle = FailingFetchIdleCLI(
                {
                    "alive": True,
                    "gpu_util": 5.0,
                    "log_mtime_epoch": now_ep - 2400.0,
                    "remote_now_epoch": now_ep,
                }
            )
            submit_job(JobSpec(job_id="idle-job", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"]), cfg, cli_idle)
            warn_buf = io.StringIO()
            idle_info = stop_job("idle-job", cfg, cli_idle, warn_stream=warn_buf)
            self.assertFalse(idle_info["fetched_before_stop"])
            self.assertIn("pre-stop fetch failed", warn_buf.getvalue())
            self.assertIn(("stop", "idle-job"), cli_idle.calls)
            self.assertGreater(idle_info["cu_spent"], 0.0)

    def test_durable_checkpoints_auto_enabled_at_est_cu_5_and_warns_when_disabled(self) -> None:
        from fleet.colab import _spec_from_args, build_parser, resolve_durable_checkpoints

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = self._make_source(root)
            state = root / "state"
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)

            # est-cu >= 5 enables Drive automatically without --drive
            spec_auto = JobSpec(
                job_id="long-l4",
                command=["python", "train.py"],
                source_dir=src,
                allow_paths=["train.py"],
                gpu="L4",
                estimated_cu=20.0,
            )
            use_d, auto_d, warn_d = resolve_durable_checkpoints(spec_auto)
            self.assertTrue(use_d)
            self.assertTrue(auto_d)
            self.assertIsNone(warn_d)

            fake_auto = FakeColabCLI()
            mf_auto = submit_job(spec_auto, cfg, fake_auto)
            self.assertTrue(mf_auto["use_drive"])
            self.assertTrue(mf_auto["drive_auto_enabled"])
            self.assertIn(("drivemount", "-s", "long-l4", "/content/drive"), fake_auto.calls)

            # Boundary: exactly est-cu == 5.0 also auto-enables Drive
            spec_eq5 = JobSpec(job_id="eq5", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"], estimated_cu=5.0)
            self.assertEqual(resolve_durable_checkpoints(spec_eq5)[:2], (True, True))

            # Below threshold on CPU stays headless with no warning
            spec_short = JobSpec(job_id="short-cpu", command=["python", "train.py"], source_dir=src, allow_paths=["train.py"], estimated_cu=4.9)
            self.assertEqual(resolve_durable_checkpoints(spec_short), (False, False, None))

            # --no-drive overrides auto-enable and emits loud warning
            spec_no_drive = JobSpec(
                job_id="long-nodrive",
                command=["python", "train.py"],
                source_dir=src,
                allow_paths=["train.py"],
                gpu="L4",
                estimated_cu=20.0,
                no_drive=True,
            )
            use_nd, auto_nd, warn_nd = resolve_durable_checkpoints(spec_no_drive)
            self.assertFalse(use_nd)
            self.assertFalse(auto_nd)
            self.assertIsNotNone(warn_nd)
            assert warn_nd is not None
            self.assertIn("NO DURABLE CHECKPOINTS", warn_nd)

            warn_buf = io.StringIO()
            fake_nd = FakeColabCLI()
            mf_nd = submit_job(spec_no_drive, cfg, fake_nd, warn_stream=warn_buf)
            self.assertFalse(mf_nd["use_drive"])
            self.assertNotIn(("drivemount", "-s", "long-nodrive", "/content/drive"), fake_nd.calls)
            self.assertIn("NO DURABLE CHECKPOINTS", warn_buf.getvalue())

            # Dry-run reflects both auto-enabled and warning states
            write_usage_cache(state, UsageInfo(2400.0, 0.08, 0, ""))
            plan_auto = dry_run_plan(spec_auto, cfg)
            self.assertTrue(plan_auto["use_drive"])
            self.assertTrue(plan_auto["drive_auto_enabled"])
            self.assertIn("auto-enabled", format_dry_run_plan(plan_auto))

            plan_nd = dry_run_plan(spec_no_drive, cfg)
            self.assertFalse(plan_nd["use_drive"])
            self.assertIn("NO DURABLE CHECKPOINTS", format_dry_run_plan(plan_nd))

            # CLI arg parsing matches
            ap = build_parser()
            args_auto = ap.parse_args(["run", "--dir", str(src), "--allow", "train.py", "--gpu", "L4", "--est-cu", "20"])
            parsed_auto = _spec_from_args(args_auto, ["python", "train.py"], cfg)
            self.assertTrue(resolve_durable_checkpoints(parsed_auto)[0])

            args_nd = ap.parse_args(["run", "--dir", str(src), "--allow", "train.py", "--gpu", "L4", "--est-cu", "20", "--no-drive"])
            parsed_nd = _spec_from_args(args_nd, ["python", "train.py"], cfg)
            self.assertFalse(resolve_durable_checkpoints(parsed_nd)[0])
            self.assertIsNotNone(resolve_durable_checkpoints(parsed_nd)[2])

    def test_worker_preambles_require_background_process_liveness_checks(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        rule = (
            "When you wait on a background process, check it is still alive "
            "(pgrep / its pid) at every check; if it has died, rerun it or report "
            "the failure; never wait more than 20 minutes without new output from it."
        )
        for rel in ("bin/agy-worker", "bin/glm-worker", "bin/codex-worker", "docs/worker-preamble-liveness.md"):
            path = repo_root / rel
            if not path.exists() and not (repo_root / "tools" / "public-export").is_dir():
                continue  # the public mirror does not ship every worker wrapper
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=rel):
                self.assertIn(rule, text)


# --- Size prediction, size bias, session-slot wait and credit-pool pacing (11 Dec 2026) ---

import contextlib  # noqa: E402
import datetime as dt  # noqa: E402
from unittest import mock  # noqa: E402

from fleet import colab_guard as guard  # noqa: E402
from fleet import colab_routing  # noqa: E402
from fleet.colab_pace import (  # noqa: E402
    BALANCE_LOG,
    REFILLS_LOG,
    add_one_month,
    append_balance,
    balance_burn_per_day,
    classify_burn,
    compute_pace,
    cu_per_hour_from_ledger,
    detect_refill,
    effective_floor_cu,
    format_pace,
    gpu_shortfall,
    next_refill,
    push_since,
    ramped_floor,
)
from fleet.colab_routing import (  # noqa: E402
    await_colab_slot,
    memory_would_exceed,
    parse_vm_stat,
    probe_and_decide,
    size_covered,
    size_thresholds,
    size_trigger,
)
from fleet.job_size import command_signature, load_jobs, predict_from_history, predict_size  # noqa: E402

UTC = dt.timezone.utc
SURROGATE = "uv run -q --with numpy --with scipy python -I surrogate.py"


def _utc(days_ago: float = 0.0) -> dt.datetime:
    return dt.datetime.now(UTC) - dt.timedelta(days=days_ago)


def _job(start: dt.datetime, minutes: float, cmd: str, *, rss: int | None = 2800, tree: int | None = None, rc: int = 0) -> dict:
    """One ``heavy-slot`` jobs.jsonl row."""
    row = {
        "start": int(start.timestamp()),
        "end": int(start.timestamp() + minutes * 60),
        "waited": 0,
        "slot": 1,
        "label": "sim",
        "rc": rc,
        "maxrss_mb": rss,
        "cmd": cmd + " ",
    }
    if tree is not None:
        row["tree_rss_mb"] = tree
    return row


def _spend(now: dt.datetime, cu_per_day: float, days: int = 3) -> list[dict]:
    """Ledger rows that spent ``cu_per_day`` on each of the last ``days`` days."""
    moment = now - dt.timedelta(hours=1)
    return [
        {"event": "stop", "job": f"j{d}", "gpu": "CPU", "cu_spent": cu_per_day, "at": (moment - dt.timedelta(days=d)).isoformat()}
        for d in range(days)
    ]


def _write_cache(state: Path, balance: float, active: int = 0) -> None:
    write_usage_cache(state, UsageInfo(balance_cu=balance, rate_per_hour=0.0, active_assignments=active, raw_output=""))


class TestCommandSignature(unittest.TestCase):
    def test_numbers_and_output_paths_are_stripped_so_runs_of_one_job_match(self) -> None:
        self.assertEqual(command_signature("surrogate.py 0 out.jsonl 640"), "surrogate.py")
        self.assertEqual(command_signature("surrogate.py 0 out.jsonl 640"), command_signature("surrogate.py 0.2 other.jsonl 640"))
        a = f"{SURROGATE} 0 out.jsonl 640"
        b = f"{SURROGATE} 0.2 other.jsonl 640"
        self.assertEqual(command_signature(a), "uv run -q --with numpy --with scipy python -I surrogate.py")
        self.assertEqual(command_signature(a), command_signature(b))
        # The log keeps ``args.join(" ")``: a live argv is signed the same way.
        self.assertEqual(command_signature(["uv", "run", "x.py", "3"]), command_signature("uv run x.py 3 "))

    def test_the_script_and_named_targets_stay(self) -> None:
        self.assertNotEqual(command_signature("python3 a.py 1"), command_signature("python3 b.py 1"))
        self.assertNotEqual(command_signature("cargo test -p core"), command_signature("cargo build --release"))
        self.assertEqual(command_signature("pytest tests/test_x.py -k slow"), "pytest test_x.py -k slow")
        self.assertEqual(command_signature("train.py --seed=1 --out a.json -j8"), "train.py --seed= --out -j")
        self.assertEqual(command_signature("train.py --seed=1 --seed=2"), "train.py --seed=")

    def test_prefixes_and_interpreter_versions_do_not_matter(self) -> None:
        self.assertEqual(command_signature("nice -n 10 python3 train.py --seed 1"), "python train.py --seed")
        self.assertEqual(command_signature("nice -n 5 /opt/homebrew/bin/python3.12 train.py --seed 2"), "python train.py --seed")
        self.assertEqual(command_signature("FOO=1 uv run x.py 3"), "uv run x.py")

    def test_data_files_and_bare_paths_go_and_code_files_stay(self) -> None:
        self.assertEqual(command_signature("python3 eval.py preds/test.csv out.json"), "python eval.py")
        self.assertEqual(command_signature("python3 eval.py preds/test.csv out.json"), command_signature("python3 eval.py run.json"))
        self.assertEqual(command_signature("node darkcap.cjs /home/x/.local/state/rc-native/dark1"), "node darkcap.cjs")
        self.assertEqual(command_signature("bash ./tests.sh"), "bash tests.sh")
        self.assertEqual(command_signature("lake build"), "lake build")

    def test_a_long_command_signs_the_same_live_and_truncated_in_the_log(self) -> None:
        argv = ["python", "sim.py", *[f"step{i}" for i in range(80)]]
        logged = (" ".join(argv) + " ").encode("utf-8")[:300].decode("utf-8")  # what heavy-slot writes
        self.assertGreater(len(" ".join(argv)), 300)
        self.assertEqual(command_signature(argv), command_signature(logged))
        self.assertEqual(command_signature(argv), command_signature(" ".join(argv)))


class TestSizePrediction(unittest.TestCase):
    def test_largest_duration_and_tree_memory_from_past_runs(self) -> None:
        rows = [
            _job(_utc(20), 60, f"{SURROGATE} 0 out.jsonl 640", tree=22000),
            _job(_utc(10), 30, f"{SURROGATE} 0.2 other.jsonl 640", tree=21000),
            _job(_utc(2), 40, f"{SURROGATE} 0.5 third.jsonl 640", tree=21500),
            _job(_utc(1), 5, "lake build"),
        ]
        pred = predict_from_history(f"{SURROGATE} 0.7 fourth.jsonl 640", rows)
        self.assertEqual((pred.predicted_min, pred.predicted_rss_mb, pred.samples, pred.source), (60.0, 22000.0, 3, "history"))
        self.assertEqual(pred.signature, command_signature(SURROGATE))
        self.assertIsNone(predict_from_history("", rows).predicted_min)

    def test_tree_rss_wins_over_the_top_process_and_falls_back_to_it(self) -> None:
        mixed = [_job(_utc(3), 10, "a.py 1", tree=9000), _job(_utc(2), 20, "a.py 2", tree=7000)]
        self.assertEqual(predict_from_history("a.py 3", mixed).predicted_rss_mb, 9000.0)
        old_only = [_job(_utc(3), 10, "a.py 1"), _job(_utc(2), 20, "a.py 2")]
        self.assertEqual(predict_from_history("a.py 3", old_only).predicted_rss_mb, 2800.0)

    def test_killed_lost_old_and_other_jobs_do_not_count(self) -> None:
        rows = [
            _job(_utc(5), 60, "a.py 1"),
            _job(_utc(4), 1, "a.py 2", rc=130),  # killed by a signal: it ran for part of its size
            _job(_utc(3), 400, "a.py 3", rc=-1),  # lost: its end was never measured
            _job(_utc(120), 900, "a.py 4"),  # too old to describe the job
            _job(_utc(2), 900, "b.py 1"),
        ]
        pred = predict_from_history("a.py 9", rows)
        self.assertEqual((pred.predicted_min, pred.samples), (60.0, 1))

    def test_the_most_recent_runs_are_used_and_a_torn_line_is_skipped(self) -> None:
        rows = [_job(_utc(30 - i), 999 if i < 10 else 10, "a.py 1") for i in range(30)]
        self.assertEqual(predict_from_history("a.py 1", rows).predicted_min, 10.0)  # the last 20, not the first
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "jobs.jsonl"
            with log.open("w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
                fh.write(json.dumps(_job(_utc(1), 60, "a.py 1"))[:40])  # still being written
            loaded = load_jobs(log)
            self.assertEqual(len(loaded), 30)
            self.assertEqual(predict_from_history("a.py 2", loaded).predicted_min, 10.0)

    def test_no_history_falls_back_to_the_callers_estimate_then_to_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "jobs.jsonl"
            log.write_text(json.dumps(_job(_utc(1), 12, "a.py 1")) + "\n")
            known = predict_size("a.py 2", log, est_min=45)
            self.assertEqual((known.predicted_min, known.source), (12.0, "history"))
            guessed = predict_size("zz.py", log, est_min=45)
            self.assertEqual((guessed.predicted_min, guessed.predicted_rss_mb, guessed.source), (45.0, None, "est_min"))
            unknown = predict_size("zz.py", log)
            self.assertEqual((unknown.predicted_min, unknown.predicted_rss_mb, unknown.source), (None, None, "unknown"))
            self.assertEqual(predict_size(None, log).source, "unknown")


def _idle_inputs(**kw) -> colab_routing.RoutingInputs:
    """An auto-eligible job on an idle, cool Mac on mains. ``kw`` overrides any input."""
    base = dict(
        colab_ok=True,
        auto_eligible=True,
        on_battery=False,
        chip_c=40.0,
        thermal="nominal",
        in_use=False,
        locked=False,
        queue_waiting=0,
        colab_balance_cu=2315.0,  # the balance was read, with plenty above the floor
        colab_floor_cu=600.0,
    )
    base.update(kw)
    return colab_routing.RoutingInputs(**base)


SLOTS_FULL = dict(
    colab_available=False,
    colab_unavailable_reason="Colab session limit reached (3/3 active sessions)",
    session_slots_full=True,
)


class TestSizeBiasRouting(unittest.TestCase):
    """Pure ``decide_route``: a job big enough goes to Colab whatever this Mac is doing."""

    def test_a_long_or_memory_heavy_job_goes_to_colab_on_an_idle_cool_mac(self) -> None:
        cfg = colab_routing.RoutingConfig()
        long_job = decide_route(_idle_inputs(predicted_min=35.0, predicted_rss_mb=21000.0), cfg)
        self.assertEqual((long_job.target, long_job.exit_code, long_job.size_bias), ("colab", 0, True))
        self.assertEqual(long_job.triggers, ("size(pred 35 min >= 20)",))

        fat = decide_route(_idle_inputs(predicted_min=3.0, predicted_rss_mb=7000.0), cfg)
        self.assertEqual((fat.target, fat.size_bias), ("colab", True))
        self.assertEqual(fat.triggers, ("size(pred_rss 7000 MB >= 6000 MB)",))

        small = decide_route(_idle_inputs(predicted_min=10.0, predicted_rss_mb=2500.0), cfg)
        self.assertEqual((small.target, small.exit_code, small.size_bias, small.triggers), ("local", 1, False, ()))

        at_the_line = decide_route(_idle_inputs(predicted_min=20.0), cfg)
        self.assertEqual(at_the_line.target, "colab")

    def test_thresholds_come_from_config(self) -> None:
        cfg = colab_routing.RoutingConfig(size_bias_min=60.0, size_bias_rss_mb=12000.0)
        self.assertEqual(decide_route(_idle_inputs(predicted_min=35.0), cfg).target, "local")
        self.assertEqual(decide_route(_idle_inputs(predicted_rss_mb=7000.0), cfg).target, "local")
        self.assertEqual(decide_route(_idle_inputs(predicted_min=61.0), cfg).target, "colab")
        from_cfg = colab_routing.RoutingConfig.from_colab_config(ColabConfig(size_bias_min=45.0, size_bias_rss_mb=9000.0))
        self.assertEqual((from_cfg.size_bias_min, from_cfg.size_bias_rss_mb), (45.0, 9000.0))

    def test_needs_auto_eligibility_and_a_command_that_opted_in(self) -> None:
        cfg = colab_routing.RoutingConfig()
        explicit = decide_route(_idle_inputs(predicted_min=90.0, auto_eligible=False), cfg)
        self.assertEqual(explicit.target, "local")  # an explicit --colab-ok keeps the busy-Mac triggers only
        refused = decide_route(_idle_inputs(predicted_min=90.0, colab_ok=False), cfg)
        self.assertEqual((refused.target, refused.size_bias), ("local", False))
        self.assertIsNone(size_trigger(_idle_inputs(predicted_min=90.0, auto_eligible=False), cfg))

    def test_falls_back_when_the_balance_above_the_floor_does_not_cover_the_estimate(self) -> None:
        cfg = colab_routing.RoutingConfig(cu_per_hour_cpu=0.5)
        # 600 min at 0.5 CU/h is 5 CU; with a margin of 2 the balance must sit 10 CU above the floor.
        thin = decide_route(_idle_inputs(predicted_min=600.0, colab_balance_cu=605.0), cfg)
        self.assertEqual((thin.target, thin.size_bias), ("local", False))
        self.assertIn("size bias off: the balance above the floor does not cover about 5 CU x 2 margin", thin.reason)
        enough = decide_route(_idle_inputs(predicted_min=600.0, colab_balance_cu=610.0), cfg)
        self.assertEqual(enough.target, "colab")
        self.assertFalse(size_covered(_idle_inputs(predicted_min=600.0, colab_balance_cu=None), cfg))
        under_floor = decide_route(_idle_inputs(predicted_min=30.0, colab_balance_cu=580.0), cfg)
        self.assertEqual(under_floor.target, "local")
        over_daily = decide_route(_idle_inputs(predicted_min=30.0, colab_daily_ok=False), cfg)
        self.assertEqual(over_daily.target, "local")
        self.assertIn("size bias off: today's daily budget does not cover", over_daily.reason)

    def test_colab_unavailable_for_budget_or_auth_keeps_todays_fallback(self) -> None:
        cfg = colab_routing.RoutingConfig()
        dec = decide_route(
            _idle_inputs(
                predicted_min=90.0,
                colab_available=False,
                colab_unavailable_reason="Colab daily budget exhausted (100.00/100.00 CU spent)",
            ),
            cfg,
        )
        self.assertEqual((dec.target, dec.exit_code, dec.size_bias), ("local", 1, True))
        self.assertIn("colab skipped (Colab daily budget exhausted", dec.reason)

    def test_with_every_colab_slot_taken_the_job_runs_here_at_background_priority(self) -> None:
        cfg = colab_routing.RoutingConfig()
        fits = decide_route(_idle_inputs(predicted_min=90.0, mem_would_exceed=False, mem_used_mb=8000.0, mem_total_mb=36000.0, **SLOTS_FULL), cfg)
        self.assertEqual((fits.target, fits.exit_code, fits.size_bias), ("local_gentle", 2, True))
        self.assertIn("it fits in this Mac's memory, so it runs here at background priority", fits.reason)
        self.assertNotIn("waited", fits.reason)

        too_big = decide_route(
            _idle_inputs(predicted_min=90.0, mem_would_exceed=True, mem_used_mb=30000.0, mem_total_mb=36000.0, slot_waited_s=1800, **SLOTS_FULL),
            cfg,
        )
        self.assertEqual((too_big.target, too_big.exit_code), ("local_gentle", 2))
        self.assertIn("waited 30 min for a Colab slot", too_big.reason)
        self.assertIn("past its memory limit (30000 of 36000 MB in use)", too_big.reason)

        # A small job is not held back: an idle Mac runs it at normal priority, as before.
        small = decide_route(_idle_inputs(predicted_min=2.0, **SLOTS_FULL), cfg)
        self.assertEqual((small.target, small.exit_code), ("local", 1))

    def test_push_sends_every_auto_eligible_job_to_colab_and_scales_the_thresholds(self) -> None:
        cfg = colab_routing.RoutingConfig()
        pushed = decide_route(_idle_inputs(predicted_min=1.0, pace_state="PUSH", pace_scale=0.01), cfg)
        self.assertEqual((pushed.target, pushed.size_bias), ("colab", True))
        self.assertTrue(pushed.triggers[0].startswith("pace(PUSH"))
        self.assertEqual(size_thresholds(_idle_inputs(pace_state="PUSH", pace_scale=0.01), cfg), (5.0, 2000.0))
        self.assertEqual(size_thresholds(_idle_inputs(pace_state="PUSH", pace_scale=0.5), cfg), (10.0, 3000.0))
        self.assertEqual(size_thresholds(_idle_inputs(pace_state="PUSH", pace_scale=None), cfg), (20.0, 6000.0))
        for state in ("ON PACE", "EASE", "UNKNOWN", None):
            with self.subTest(pace_state=state):
                self.assertEqual(size_thresholds(_idle_inputs(pace_state=state, pace_scale=0.01), cfg), (20.0, 6000.0))
                small = decide_route(_idle_inputs(predicted_min=1.0, pace_state=state, pace_scale=0.01), cfg)
                self.assertEqual(small.target, "local")
        # PUSH is still bounded by the balance above the floor.
        broke = decide_route(_idle_inputs(predicted_min=600.0, pace_state="PUSH", colab_balance_cu=605.0), cfg)
        self.assertEqual(broke.target, "local")

    def test_decision_log_carries_the_prediction_signature_size_bias_and_pace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "routing-decisions.jsonl"
            inp = _idle_inputs(predicted_min=35.0, predicted_rss_mb=21500.0, signature="python surrogate.py", pace_state="PUSH")
            cfg = colab_routing.RoutingConfig()
            dec = decide_route(inp, cfg)
            self.assertTrue(append_routing_decision(log, dec, inp, cfg, label="sim"))
            row = json.loads(log.read_text().strip())
            self.assertEqual(row["predicted_min"], 35.0)
            self.assertEqual(row["predicted_rss_mb"], 21500.0)
            self.assertEqual(row["signature"], "python surrogate.py")
            self.assertIs(row["size_bias"], True)
            self.assertEqual(row["pace_state"], "PUSH")
            self.assertEqual(row["est_cu"], round(35.0 / 60 * 0.5, 4))
            for key in ("predicted_min", "predicted_rss_mb", "signature", "size_bias", "pace_state"):
                self.assertIn(key, row)

    def test_memory_guard_arithmetic_and_vm_stat_parsing(self) -> None:
        self.assertIsNone(memory_would_exceed(None, 8000.0, 36000.0, 0.85))
        self.assertIsNone(memory_would_exceed(22000.0, None, 36000.0, 0.85))
        self.assertIsNone(memory_would_exceed(22000.0, 8000.0, None, 0.85))
        self.assertTrue(memory_would_exceed(22000.0, 10000.0, 36000.0, 0.85))
        self.assertFalse(memory_would_exceed(22000.0, 8000.0, 36000.0, 0.85))
        vm = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                              12,345.\n"
            "Pages active:                           600,000.\n"
            "Pages inactive:                         500,000.\n"
            "Pages wired down:                       400,000.\n"
            "Pages occupied by compressor:            50,000.\n"
            "Compressions: 12345.\n"
        )
        self.assertEqual(parse_vm_stat(vm), (16384, 1_050_000.0))
        self.assertEqual(parse_vm_stat("nothing here"), None)


def _probe(**kw) -> tuple:
    """``probe_and_decide`` with this Mac reading as idle, cool and on mains."""
    kwargs = dict(
        heavy_slot_dir=kw.pop("heavy_slot_dir", None),
        colab_availability_fn=kw.pop("availability", lambda cfg: (True, "ok")),
        sleep_fn=kw.pop("sleep", lambda s: None),
        usage_fn=kw.pop("usage", None),
        mem_probe_fn=kw.pop("memory", lambda: (36000.0, 8000.0)),
        warn=kw.pop("warn", lambda msg: None),
    )
    kwargs.update(kw)
    with mock.patch.object(colab_routing, "_probe_on_battery", return_value=False), \
        mock.patch.object(colab_routing, "_probe_glancebar", return_value=(40.0, "nominal")), \
        mock.patch.object(colab_routing, "_probe_in_use_and_locked", return_value=(False, False)), \
        mock.patch.object(colab_routing, "_probe_local_worker", return_value=None), \
        mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("HEAVY_SLOT_EST_MIN", None)
        os.environ.pop("REMOTE_RUN", None)
        return probe_and_decide(**kwargs)


class TestProbeAndDecideSizeBias(unittest.TestCase):
    BIG = [SURROGATE, "0.4", "fourth.jsonl", "640"]

    def _setup(self, td: str, *, on_pace: bool = True) -> tuple[Path, ColabConfig, Path]:
        base = Path(td)
        state, hs = base / "colab", base / "heavy-slot"
        hs.mkdir()
        _write_cache(state, 2315.0)
        if on_pace:
            # 75 CU a day is on pace for 2,265 CU over an assumed 30 days, so pace does not decide.
            (state / "ledger.jsonl").write_text("\n".join(json.dumps(r) for r in _spend(_utc(), 75.0)) + "\n")
        history = [
            _job(_utc(5), 34, f"{SURROGATE} 0 out.jsonl 640", tree=21000),
            _job(_utc(2), 36, f"{SURROGATE} 0.2 other.jsonl 640", tree=21500),
        ]
        (hs / "jobs.jsonl").write_text("\n".join(json.dumps(r) for r in history) + "\n")
        return state, ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0), hs

    def test_a_big_job_is_predicted_from_history_and_routed_to_colab_on_an_idle_mac(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            dec, inputs, _ = _probe(colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG)
            self.assertEqual((dec.target, dec.exit_code, dec.size_bias), ("colab", 0, True))
            self.assertEqual(inputs.predicted_min, 36.0)
            self.assertEqual(inputs.predicted_rss_mb, 21500.0)  # the larger tree peak of 21,000 and 21,500
            self.assertEqual(inputs.signature, "uv run -q --with numpy --with scipy python -I surrogate.py")
            self.assertEqual(inputs.pace_state, "ON PACE")
            self.assertEqual(dec.triggers, ("size(pred 36 min >= 20)",))
            # The reading the decision used is in the balance log, in the documented shape.
            rows = [json.loads(line) for line in (state / BALANCE_LOG).read_text().splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(sorted(rows[0]), ["active", "at", "balance_cu", "rate_per_hour"])
            self.assertEqual(rows[0]["balance_cu"], 2315.0)

    def test_a_small_job_stays_local_and_nothing_is_asked_of_colab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            asked: list[int] = []
            dec, inputs, _ = _probe(
                colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=["lake", "build"],
                availability=lambda cfg: asked.append(1) or (True, "ok"),
            )
            self.assertEqual((dec.target, dec.size_bias), ("local", False))
            self.assertEqual((inputs.predicted_min, inputs.signature, inputs.pace_state), (None, "lake build", "ON PACE"))
            self.assertEqual(asked, [])  # no trigger: no availability check, so no live probe
            _dec, inputs, _ = _probe(colab_ok=False, cfg=cfg, heavy_slot_dir=hs, command=["lake", "build"])
            self.assertIsNone(inputs.signature)
            self.assertIsNone(inputs.pace_state)

    def test_size_bias_waits_for_a_balance_that_does_not_cover_the_job(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, _cfg, hs = self._setup(td)
            cfg = ColabConfig(state_dir=state, balance_floor_cu=2315.0, daily_budget_cu=100.0)
            dec, inputs, _ = _probe(colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG)
            self.assertEqual((dec.target, dec.size_bias, inputs.predicted_min), ("local", False, 36.0))
            self.assertIn("size bias off", dec.reason)

    def test_the_callers_estimate_is_used_when_there_is_no_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            dec, inputs, _ = _probe(colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, est_min=45.0, command=["cargo", "test", "--release"])
            self.assertEqual((inputs.predicted_min, inputs.signature), (45.0, "cargo test --release"))
            self.assertEqual(dec.target, "colab")
            self.assertIn("est_min=45>10", dec.triggers)

    def test_slots_full_runs_locally_at_background_priority_when_the_job_fits_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            slept: list[int] = []
            dec, inputs, _ = _probe(
                colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG,
                availability=lambda cfg: (False, SLOTS_FULL["colab_unavailable_reason"]),
                sleep=slept.append, memory=lambda: (64000.0, 20000.0),
            )
            self.assertEqual((dec.target, dec.exit_code, dec.size_bias), ("local_gentle", 2, True))
            self.assertIs(inputs.mem_would_exceed, False)
            self.assertEqual((inputs.slot_waited_s, slept), (0, []))

    def test_slots_full_waits_for_a_colab_slot_when_the_job_would_not_fit_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            slept: list[int] = []
            said: list[str] = []
            readings = iter([UsageInfo(2315.0, 0.4, 3, ""), UsageInfo(2314.0, 0.4, 3, ""), UsageInfo(2313.0, 0.0, 1, "")])

            def availability(cfg):
                return (False, SLOTS_FULL["colab_unavailable_reason"]) if len(slept) < 3 else (True, "ok")

            dec, inputs, _ = _probe(
                colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG,
                availability=availability, usage=lambda cfg: next(readings), sleep=slept.append,
                memory=lambda: (36000.0, 20000.0), warn=said.append,
            )
            self.assertEqual((dec.target, dec.exit_code, dec.size_bias), ("colab", 0, True))
            self.assertIs(inputs.mem_would_exceed, True)  # 21.5 GB on top of 20 GB is past 85% of 36 GB
            self.assertEqual(inputs.slot_waited_s, 180)
            self.assertEqual(slept, [60, 60, 60])
            self.assertTrue(said[0].startswith("every Colab session slot is taken"))
            self.assertEqual(said[-1], "a Colab session slot came free")

    def test_the_wait_gives_up_after_the_limit_and_the_job_runs_here_gently(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, _cfg, hs = self._setup(td)
            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0, size_bias_slot_wait_min=3)
            dec, inputs, _ = _probe(
                colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG,
                availability=lambda cfg: (False, SLOTS_FULL["colab_unavailable_reason"]),
                usage=lambda cfg: UsageInfo(2315.0, 0.4, 3, ""), sleep=lambda s: None, memory=lambda: (36000.0, 20000.0),
            )
            self.assertEqual((dec.target, dec.exit_code, dec.size_bias), ("local_gentle", 2, True))
            self.assertEqual(inputs.slot_waited_s, 180)
            self.assertIn("waited 3 min for a Colab slot; colab skipped (Colab session limit reached", dec.reason)

    def test_the_wait_ends_when_colab_refuses_for_another_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            spent = "Colab daily budget exhausted (100.00/100.00 CU spent)"
            answers = iter([(False, SLOTS_FULL["colab_unavailable_reason"]), (False, spent)])
            dec, inputs, _ = _probe(
                colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG,
                availability=lambda cfg: next(answers, (False, spent)),
                usage=lambda cfg: UsageInfo(2315.0, 0.4, 1, ""),  # a slot is free, but the budget is gone
                sleep=lambda s: None, memory=lambda: (36000.0, 20000.0),
            )
            # Waiting longer cannot help: it is the daily budget now, so today's fallback applies.
            self.assertEqual((dec.target, dec.exit_code, inputs.slot_waited_s), ("local", 1, 60))
            self.assertIn("colab skipped (Colab daily budget exhausted", dec.reason)

    def test_unknown_memory_never_waits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td)
            slept: list[int] = []
            dec, inputs, _ = _probe(
                colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=self.BIG,
                availability=lambda cfg: (False, SLOTS_FULL["colab_unavailable_reason"]),
                sleep=slept.append, memory=lambda: (36000.0, None),
            )
            self.assertEqual((dec.target, inputs.mem_would_exceed, slept), ("local_gentle", None, []))
            self.assertIn("its memory need is unknown", dec.reason)

    def test_push_routes_a_small_auto_eligible_job_to_colab(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, cfg, hs = self._setup(td, on_pace=False)  # a balance was read and nothing was spent
            dec, inputs, _ = _probe(colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=True, command=["lake", "build"])
            self.assertEqual((dec.target, inputs.pace_state), ("colab", "PUSH"))
            self.assertTrue(dec.triggers[0].startswith("pace(PUSH"))
            explicit, _inputs, _ = _probe(colab_ok=True, cfg=cfg, heavy_slot_dir=hs, auto_eligible=False, command=["lake", "build"])
            self.assertEqual(explicit.target, "local")

    def test_await_colab_slot_stops_when_the_caller_is_gone(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = ColabConfig(state_dir=Path(td))
            ok, _reason, waited = await_colab_slot(
                cfg=cfg, availability_fn=lambda cfg: (True, "ok"), sleep_fn=lambda s: None,
                max_wait_min=30, parent_pid=999_999, warn=lambda m: None,
            )
            self.assertEqual((ok, waited), (False, 0))
            ok, _reason, waited = await_colab_slot(
                cfg=cfg, availability_fn=lambda cfg: (True, "ok"), sleep_fn=lambda s: None,
                max_wait_min=2, parent_pid=os.getppid(), warn=lambda m: None,
            )
            self.assertEqual((ok, waited), (True, 60))

    def test_offload_target_cli_reports_the_prediction_and_the_size_bias(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir()
            work = base / "proj"
            _init_git_repo(work)
            (work / "sim.py").write_text("print(1)\n")
            subprocess.run(["git", "-C", str(work), "add", "sim.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True)
            state, hs = base / "colab", base / "heavy-slot"
            hs.mkdir()
            _write_cache(state, 2315.0)
            (hs / "jobs.jsonl").write_text(json.dumps(_job(_utc(1), 48, "python3 sim.py --seed 1 --out a.json")) + "\n")
            cfg_path = base / "on.toml"
            cfg_path.write_text(f'[colab]\nstate_dir = "{state}"\n[auto]\nenabled = true\n')
            env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HEAVY_SLOT_DIR": str(hs)}
            r = subprocess.run(
                [str(repo_root / "bin/offload-target"), "--no-log", "--json", "--config", str(cfg_path), "--", "python3", "sim.py", "--seed", "2", "--out", "b.json"],
                cwd=work, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            d = json.loads(r.stdout)
            self.assertEqual(d["target"], "colab")
            self.assertIs(d["size_bias"], True)
            self.assertEqual(d["signature"], "python sim.py --seed --out")
            self.assertEqual(d["predicted_min"], 48.0)
            self.assertIn(d["pace_state"], ("PUSH", "ON PACE", "EASE"))


def _pace_cfg(td: str, **kw) -> tuple[Path, ColabConfig]:
    state = Path(td) / "colab-runs"
    return state, ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0, **kw)


def _balance_rows(first_balance: float, now: dt.datetime) -> list[dict]:
    return [
        {"at": (now - dt.timedelta(days=d)).isoformat(), "balance_cu": b}
        for d, b in ((20, first_balance), (3, first_balance - 1.0), (0, first_balance - 3.0))
    ]


class TestColabPace(unittest.TestCase):
    def test_every_reading_is_logged_in_the_documented_shape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state, _cfg = _pace_cfg(td)
            at = dt.datetime(2026, 12, 11, 0, 34, tzinfo=UTC)
            row = append_balance(state, 2315.0, 0.08, 1, at=at)
            spend = [{"event": "stop", "cu_spent": 0.5, "at": (at + dt.timedelta(minutes=30)).isoformat()}]
            append_balance(state, 2314.5, None, 0, at=at + dt.timedelta(hours=1), ledger_rows=spend)
            rows = [json.loads(line) for line in (state / BALANCE_LOG).read_text().splitlines()]
            self.assertEqual(rows[0], {"at": "2026-12-11T00:34:00+00:00", "balance_cu": 2315.0, "rate_per_hour": 0.08, "active": 1})
            self.assertEqual(sorted(rows[1]), ["active", "at", "balance_cu", "rate_per_hour"])
            self.assertEqual(row["balance_cu"], 2315.0)
            self.assertFalse((state / REFILLS_LOG).exists())

    def test_a_rise_of_500_cu_or_more_is_a_refill_and_is_dated(self) -> None:
        self.assertIsNone(detect_refill(2315.0, 2316.0))
        self.assertIsNone(detect_refill(2315.0, 2814.99))
        self.assertIsNone(detect_refill(2315.0, 2315.0))
        self.assertIsNone(detect_refill(2500.0, 2315.0))
        self.assertIsNone(detect_refill(None, 2815.0))
        self.assertEqual(detect_refill(2315.0, 2500.0, spend_between_cu=40.0) is None, True)
        self.assertEqual(detect_refill(2315.0, 2815.0), 500.0)
        self.assertEqual(detect_refill(2000.0, 2100.0, spend_between_cu=450.0), 550.0)  # spent while it arrived
        with tempfile.TemporaryDirectory() as td:
            state, _cfg = _pace_cfg(td)
            at = dt.datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
            for days, balance in ((0, 2315.0), (1, 1800.0), (2, 1750.0), (3, 1900.0), (4, 1950.0)):
                append_balance(state, balance, at=at + dt.timedelta(days=days))
            self.assertFalse((state / REFILLS_LOG).exists())  # +150 and +50 are corrections, not refills
            refill_at = at + dt.timedelta(days=5)
            append_balance(state, 3700.0, at=refill_at)
            self.assertEqual(
                json.loads((state / REFILLS_LOG).read_text().strip()),
                {"at": refill_at.isoformat(timespec="seconds"), "size_cu": 1750.0},
            )

    def test_next_refill_from_a_refill_seen_the_configured_day_or_assumed(self) -> None:
        now = dt.datetime(2026, 12, 11, 12, tzinfo=UTC)
        seen = [{"at": "2026-12-05T09:00:00+00:00", "size_cu": 1750.0}]
        nxt, assumed = next_refill(seen, refill_day=3, first_reading=None, now=now)  # a refill seen wins
        self.assertEqual((nxt, assumed), (dt.datetime(2027, 1, 5, 9, tzinfo=UTC), False))
        month_end = [{"at": "2026-11-30T00:00:00+00:00", "size_cu": 2000.0}]
        self.assertEqual(next_refill(month_end, refill_day=None, first_reading=None, now=now)[0], dt.datetime(2026, 12, 30, tzinfo=UTC))
        # The projected refill passed with none seen: the next is a month further on.
        late = next_refill(month_end, refill_day=None, first_reading=None, now=dt.datetime(2027, 1, 2, tzinfo=UTC))
        self.assertEqual(late, (dt.datetime(2027, 1, 30, tzinfo=UTC), False))
        self.assertEqual(add_one_month(dt.datetime(2027, 1, 31, tzinfo=UTC)), dt.datetime(2027, 2, 28, tzinfo=UTC))

        self.assertEqual(next_refill([], refill_day=3, first_reading=None, now=now), (dt.datetime(2027, 1, 3, tzinfo=UTC), False))
        self.assertEqual(next_refill([], refill_day=11, first_reading=None, now=now)[0], dt.datetime(2027, 1, 11, tzinfo=UTC))
        on_the_day = dt.datetime(2026, 12, 11, 1, tzinfo=UTC)
        self.assertEqual(next_refill([], refill_day=11, first_reading=None, now=on_the_day)[0], dt.datetime(2026, 12, 11, tzinfo=UTC))

        first = dt.datetime(2026, 11, 20, 8, tzinfo=UTC)
        self.assertEqual(next_refill([], refill_day=None, first_reading=first, now=now), (dt.datetime(2026, 12, 20, 8, tzinfo=UTC), True))
        rolled = next_refill([], refill_day=None, first_reading=first, now=dt.datetime(2027, 1, 4, tzinfo=UTC))
        self.assertEqual(rolled, (dt.datetime(2027, 1, 19, 8, tzinfo=UTC), True))

    def test_balance_burn_ignores_refills_and_needs_a_window(self) -> None:
        now = dt.datetime(2026, 12, 11, 12, tzinfo=UTC)

        def row(days_ago: float, balance: float) -> dict:
            return {"at": (now - dt.timedelta(days=days_ago)).isoformat(), "balance_cu": balance}

        self.assertEqual(balance_burn_per_day([row(0, 10.0)], now), (None, None))
        self.assertEqual(balance_burn_per_day([row(1, 10.0), row(0, 9.0)], now), (1.0, 1.0))
        self.assertEqual(balance_burn_per_day([row(0.1, 10.0), row(0, 9.0)], now), (None, None))  # 2.4 h of log
        self.assertEqual(balance_burn_per_day([row(4, 10.0), row(3.5, 9.0)], now), (None, None))  # nothing read inside the window
        self.assertEqual(balance_burn_per_day([row(4, 10.0), row(0, 9.0)], now), (0.3333, 3.0))  # 1 CU somewhere in the last four days
        # Spent 60 CU inside the window; the refill in the middle is not negative burn.
        rows = [row(4, 500.0), row(3.2, 480.0), row(3.0, 470.0), row(2.0, 440.0), row(1.0, 2470.0), row(0, 2440.0)]
        self.assertEqual(balance_burn_per_day(rows, now), (20.0, 3.0))

    def test_account_forecast_counts_overlapping_debits_once(self) -> None:
        now = dt.datetime(2026, 12, 16, 4, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            _, cfg = _pace_cfg(td, refill_day=5)
            def report(start, end, age=0):
                rows = [{"at": (now - dt.timedelta(hours=h)).isoformat(), "balance_cu": b}
                        for h, b in ((72, start), (age, end))]
                return compute_pace(cfg, now=now, ledger_rows=_spend(now, 60.0),
                                    balance_rows=rows, refills=[], persist=False)
            pace = report(2260, 2200)
            self.assertEqual(60.0, pace.actual_cu_per_day)
            self.assertEqual(20.0, pace.balance_cu_per_day)
            self.assertEqual(80.0, pace.as_dict()["account_days_to_floor"])
            self.assertIn("80 days", format_pace(pace))
            self.assertIn("overlapping jobs", format_pace(pace))
            self.assertIsNone(report(2200, 2200).account_days_to_floor)
            self.assertIsNone(report(2260, 2200, age=2).account_days_to_floor)
            self.assertEqual(0.0, report(605, 599).account_days_to_floor)

    def test_pace_target_actual_and_state(self) -> None:
        now = dt.datetime(2026, 12, 11, 12, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            state, cfg = _pace_cfg(td, refill_day=5)
            spend = [{"event": "stop", "cu_spent": 3.0, "at": (now - dt.timedelta(days=0.5)).isoformat()}]
            pace = compute_pace(cfg, now=now, ledger_rows=spend, balance_rows=_balance_rows(2315.0, now))
            # 2,262 CU to spend in the 24.5 days to the refill; the ledger spent 1.0 a day and the
            # balance log agrees.
            days = 24.5
            self.assertEqual((pace.balance_cu, pace.refill_at, pace.refill_assumed, pace.days_to_refill), (2312.0, "2027-01-05", False, days))
            self.assertEqual(pace.target_cu_per_day, round(2262.0 / days, 4))
            # The ledger spent 1.0 a day. The balance log, measured from its reading three days ago,
            # shows 0.67: the higher of the two is the actual burn.
            self.assertEqual((pace.ledger_cu_per_day, pace.balance_cu_per_day, pace.actual_cu_per_day), (1.0, 0.6667, 1.0))
            self.assertEqual((pace.state, pace.floor_cu, pace.end_floor_cu, pace.push_hours), ("PUSH", 600.0, 50.0, 0.0))
            self.assertEqual(pace.shortfall_ratio, round(1.0 / (2262.0 / days), 4))
            self.assertAlmostEqual(pace.shortfall_cu, (2262.0 / days - 1.0) * days, places=2)
            self.assertEqual(compute_pace(cfg, now=now, ledger_rows=_spend(now, 85.0), balance_rows=_balance_rows(2315.0, now)).state, "ON PACE")
            self.assertEqual(compute_pace(cfg, now=now, ledger_rows=_spend(now, 120.0), balance_rows=_balance_rows(2315.0, now)).state, "EASE")
            # The ledger alone is enough once a balance has been read; with none the pace is unknown.
            append_balance(state, 2312.0, at=now)
            self.assertEqual(compute_pace(cfg, now=now, ledger_rows=_spend(now, 85.0)).state, "ON PACE")
            self.assertEqual(compute_pace(cfg, now=now, ledger_rows=_spend(now, 85.0), balance_rows=[]).state, "UNKNOWN")
            self.assertEqual(effective_floor_cu(cfg, now=now), 600.0)  # nothing on disk yet: the mid-cycle floor
        self.assertEqual(classify_burn(100.0, 89.9), "PUSH")  # under 90% of target
        self.assertEqual(classify_burn(100.0, 90.1), "ON PACE")
        self.assertEqual(classify_burn(100.0, 109.9), "ON PACE")
        self.assertEqual(classify_burn(100.0, 110.6), "EASE")  # over 110% of target
        self.assertEqual(classify_burn(0.4, 0.6), "ON PACE")  # over target, but by less than 0.5 CU a day
        self.assertEqual(classify_burn(100.0, None), "UNKNOWN")
        self.assertEqual(classify_burn(0.0, 0.0), "ON PACE")
        self.assertEqual(classify_burn(0.0, 0.6), "EASE")

    def test_the_floor_ramps_down_to_the_end_floor_over_the_last_seven_days(self) -> None:
        self.assertEqual(ramped_floor(600.0, 50.0, 30), 600.0)
        self.assertEqual(ramped_floor(600.0, 50.0, 7), 600.0)
        self.assertEqual(ramped_floor(600.0, 50.0, 3.5), 325.0)
        self.assertEqual(ramped_floor(600.0, 50.0, 0), 50.0)
        self.assertEqual(ramped_floor(600.0, 50.0, None), 600.0)
        self.assertEqual(ramped_floor(40.0, 50.0, 0), 50.0)  # never below the end floor
        with tempfile.TemporaryDirectory() as td:
            state, cfg = _pace_cfg(td, refill_day=14)
            mid = dt.datetime(2026, 12, 11, 12, tzinfo=UTC)  # two and a half days before the refill
            append_balance(state, 2315.0, at=mid)
            self.assertAlmostEqual(effective_floor_cu(cfg, now=mid), 50.0 + 550.0 * 2.5 / 7.0, places=3)
            # On the last evening the floor is 51.6 CU, so a 70 CU balance launches where 600 refused it.
            eve = dt.datetime(2026, 12, 13, 23, 30, tzinfo=UTC)
            _write_cache(state, 70.0)
            ok, why = check_colab_availability(cfg, probe_live=False, now=eve)
            self.assertTrue(ok, why)
            self.assertFalse(check_colab_availability(cfg, probe_live=False, now=mid)[0])
            rows = [{"at": mid.isoformat(), "balance_cu": 70.0}]
            last_day = compute_pace(cfg, now=dt.datetime(2026, 12, 14, tzinfo=UTC), balance_rows=rows)
            self.assertEqual((last_day.days_to_refill, last_day.floor_cu), (0.0, 50.0))
            self.assertEqual(last_day.target_cu_per_day, 40.0)  # all that is left, in the half day that remains

    def test_push_is_remembered_so_48_hours_can_be_said(self) -> None:
        now = dt.datetime(2026, 12, 11, 12, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            began = now - dt.timedelta(hours=50)
            self.assertEqual(push_since(state, "PUSH", began), began)
            self.assertEqual(push_since(state, "PUSH", now), began)  # still the same PUSH
            self.assertIsNone(push_since(state, "EASE", now))
            self.assertEqual(push_since(state, "PUSH", now), now)  # a new PUSH starts again

    def test_rates_come_from_the_ledger_and_shortfalls_become_gpu_hours(self) -> None:
        def run(job: str, gpu: str, start: str, hours: float, cu: float) -> list[dict]:
            began = dt.datetime.fromisoformat(start)
            end = (began + dt.timedelta(hours=hours)).isoformat()
            return [
                {"event": "start", "job": job, "gpu": gpu, "at": start},
                {"event": "stop", "job": job, "gpu": gpu, "cu_spent": cu, "at": end},
                {"event": "run_end", "job": job, "gpu": gpu, "cu_spent": cu, "at": end},  # an echo, not a second run
            ]

        rows = [
            *run("a", "L4", "2026-12-05T10:00:00+00:00", 2.0, 8.85),
            *run("b", "L4", "2026-12-05T14:00:00+00:00", 1.0, 4.0),
            *run("c", "L4", "2026-12-05T16:00:00+00:00", 4.0, 20.0),
            *run("d", "CPU", "2026-12-05T10:00:00+00:00", 1.0, 0.5),
            *run("e", "tiny", "2026-12-05T10:00:00+00:00", 0.01, 0.02),  # under 12 minutes: not a rate
        ]
        self.assertEqual(cu_per_hour_from_ledger(rows, "L4"), 4.425)
        self.assertIsNone(cu_per_hour_from_ledger(rows, "A100"))
        hours = gpu_shortfall(rows, 1700.0, {"L4": 4.8, "A100": 12.0})
        self.assertEqual(hours[0], {"gpu": "L4", "cu_per_hour": 4.425, "rate_source": "ledger", "hours": round(1700.0 / 4.425, 1)})
        self.assertEqual(hours[1], {"gpu": "A100", "cu_per_hour": 12.0, "rate_source": "estimate", "hours": 141.7})

    def test_format_says_when_the_refill_date_is_assumed_and_holds_the_gpu_number_back_for_48_h(self) -> None:
        nowhere = ColabConfig(state_dir=Path("/nonexistent-colab-pace-state"))
        reading = [{"at": "2026-12-11T00:00:00+00:00", "balance_cu": 2315.0}]
        assumed = compute_pace(nowhere, balance_rows=reading, persist=False)
        self.assertEqual((assumed.state, assumed.refill_assumed), ("PUSH", True))
        text = format_pace(assumed)
        self.assertIn("Colab pool: 2315.00 CU", text)
        self.assertIn("(refill date assumed: 30 days from the first reading)", text)
        self.assertIn("-> PUSH", text)
        self.assertNotIn("GPU work", text)
        gpu = [{"gpu": "L4", "cu_per_hour": 4.25, "rate_source": "ledger", "hours": 400.0}, {"gpu": "A100", "cu_per_hour": 12.0, "rate_source": "estimate", "hours": 141.7}]
        for state, shows in (("PUSH", True), ("ON PACE", False)):
            with self.subTest(state=state):
                pace = assumed.__class__(**{**assumed.as_dict(), "state": state, "push_hours": 53.0, "shortfall_cu": 1700.0})
                out = format_pace(pace, gpu)
                self.assertEqual("GPU work" in out, shows)
        self.assertIn("the projected surplus above the end floor is 1700 CU.", format_pace(assumed.__class__(**{**assumed.as_dict(), "push_hours": 53.0, "shortfall_cu": 1700.0}), gpu))
        self.assertIn("400 h on L4 (ledger), 141.7 h on A100 (estimate)", format_pace(assumed.__class__(**{**assumed.as_dict(), "push_hours": 53.0, "shortfall_cu": 1700.0}), gpu))
        self.assertIn("GPU is opt-in only", format_pace(assumed.__class__(**{**assumed.as_dict(), "push_hours": 53.0, "shortfall_cu": 1700.0}), gpu))
        self.assertIn("unknown", format_pace(compute_pace(nowhere, persist=False)))

    def test_colab_run_pace_prints_balance_refill_target_actual_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state, _cfg = _pace_cfg(td)
            now = dt.datetime.now(UTC)
            for days, balance in ((10, 1900.0), (6, 1850.0), (5, 3800.0), (2, 3780.0), (0, 3770.0)):  # a refill seen five days ago
                append_balance(state, balance, at=now - dt.timedelta(days=days))
            cfg_path = base / "colab.toml"
            cfg_path.write_text(f'[colab]\nstate_dir = "{state}"\n[budget]\nbalance_floor_cu = 600.0\nend_of_cycle_floor_cu = 50.0\n')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = colab_main(["--config", str(cfg_path), "pace", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["balance_cu"], 3770.0)
            self.assertEqual(data["refill_at"], add_one_month(now - dt.timedelta(days=5)).strftime("%Y-%m-%d"))
            self.assertIs(data["refill_assumed"], False)
            self.assertEqual(data["state"], "PUSH")
            self.assertGreater(data["target_cu_per_day"], 100.0)
            self.assertEqual(data["actual_cu_per_day"], 10.0)  # 30 CU fell over the last three days
            for key in ("balance_cu", "refill_at", "target_cu_per_day", "actual_cu_per_day", "state"):
                self.assertIn(key, data)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(colab_main(["--config", str(cfg_path), "pace"]), 0)
            text = buf.getvalue()
            for needle in ("Colab pool: 3770.00 CU", f"Refill: {data['refill_at']}", "CU/day", "-> PUSH", "Floor now: 600 CU"):
                self.assertIn(needle, text)
            self.assertNotIn("assumed", text)

    def test_colab_run_usage_logs_the_reading_with_or_without_the_log_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state, _cfg = _pace_cfg(td)
            cfg_path = base / "colab.toml"
            cfg_path.write_text(f'[colab]\nstate_dir = "{state}"\n')
            calls: list[int] = []

            def fake_usage(self, timeout: int = 120) -> UsageInfo:
                calls.append(timeout)
                return UsageInfo(2315.0, 0.08, 1, "Current balance: 2315.00 compute units\nUsage rate: 0.08/hr\nActive assignments: 1\n")

            with mock.patch.object(ColabCLI, "usage", fake_usage), contextlib.redirect_stdout(io.StringIO()) as buf:
                rc = colab_main(["--config", str(cfg_path), "usage", "--log", "--json"])
            self.assertEqual((rc, calls), (0, [120]))
            data = json.loads(buf.getvalue())
            self.assertEqual(data["balance_cu"], 2315.0)
            self.assertEqual(data["balance_log"], str(state / BALANCE_LOG))
            self.assertIn("pace", data)
            rows = [json.loads(line) for line in (state / BALANCE_LOG).read_text().splitlines()]
            self.assertEqual([(r["balance_cu"], r["rate_per_hour"], r["active"]) for r in rows], [(2315.0, 0.08, 1)])
            self.assertEqual(sorted(rows[0]), ["active", "at", "balance_cu", "rate_per_hour"])
            # The morning check's `colab-run usage --json` needs no change: it logs too.
            buf = io.StringIO()
            with mock.patch.object(ColabCLI, "usage", fake_usage), contextlib.redirect_stdout(buf):
                self.assertEqual(colab_main(["--config", str(cfg_path), "usage"]), 0)
            self.assertEqual(len((state / BALANCE_LOG).read_text().splitlines()), 2)
            self.assertIn("Pace: PUSH; see `colab-run pace`", buf.getvalue())
            self.assertTrue(json.loads((state / "usage-cache.json").read_text())["balance_logged"])

    def test_a_routing_decision_logs_a_cached_reading_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            _write_cache(state, 2315.0, active=2)
            self.assertEqual(guard.log_cached_balance(state).balance_cu, 2315.0)
            self.assertEqual(guard.log_cached_balance(state).balance_cu, 2315.0)  # the same reading, not logged twice
            self.assertEqual(len((state / BALANCE_LOG).read_text().splitlines()), 1)
            _write_cache(state, 2314.0, active=2)  # a new reading
            guard.log_cached_balance(state)
            self.assertEqual(len((state / BALANCE_LOG).read_text().splitlines()), 2)
            self.assertIsNone(guard.log_cached_balance(Path(td) / "elsewhere"))

    def test_a_failed_live_probe_is_not_repeated_on_every_eligible_job(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            self.assertFalse(guard.usage_probe_on_hold(state))
            guard.record_usage(state, UsageInfo(None, None, None, "Error: something broke"))
            self.assertTrue(guard.usage_probe_on_hold(state))
            self.assertFalse((state / BALANCE_LOG).exists())  # no balance, no row
            # A size-biased or PUSH job asks Colab on an idle Mac: after a failed probe it waits
            # instead of starting the CLI again for each one.
            calls: list[int] = []

            class CountingCLI(FakeColabCLI):
                def usage(self, timeout: int = 120) -> UsageInfo:
                    calls.append(timeout)
                    return UsageInfo(2315.0, None, 0, "")

            cfg = ColabConfig(state_dir=state, balance_floor_cu=600.0, daily_budget_cu=100.0)
            ok, why = check_colab_availability(cfg, cli=CountingCLI(), probe_live=True)
            self.assertEqual((ok, calls), (False, []))
            self.assertIn("cannot read", why)
            guard.record_usage(state, UsageInfo(2315.0, None, 0, ""))
            self.assertFalse(guard.usage_probe_on_hold(state))
            self.assertTrue(check_colab_availability(cfg, probe_live=False)[0])

    def test_config_knobs_and_their_defaults(self) -> None:
        defaults = ColabConfig()
        self.assertEqual((defaults.size_bias_min, defaults.size_bias_rss_mb, defaults.end_of_cycle_floor_cu, defaults.refill_day), (20.0, 6000.0, 50.0, None))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "colab.toml"
            path.write_text(
                '[colab]\nstate_dir = "~/colab-state"\n'
                '[routing]\nsize_bias_min = 45.5\nsize_bias_rss_mb = 9000\nsize_bias_cu_margin = 3\nsize_bias_slot_wait_min = 10\nmem_guard_frac = 0.9\n'
                '[budget]\nend_of_cycle_floor_cu = 25\nrefill_day = 3\ncu_per_hour_cpu = 0.4\ncu_per_hour_gpu = { l4 = 5.5 }\n'
            )
            cfg = ColabConfig.load(path)
            self.assertEqual(
                (cfg.size_bias_min, cfg.size_bias_rss_mb, cfg.size_bias_cu_margin, cfg.size_bias_slot_wait_min, cfg.mem_guard_frac),
                (45.5, 9000.0, 3.0, 10.0, 0.9),
            )
            self.assertEqual((cfg.end_of_cycle_floor_cu, cfg.refill_day, cfg.cu_per_hour_cpu, cfg.cu_per_hour_gpu), (25.0, 3, 0.4, {"L4": 5.5}))
            path.write_text('[budget]\nrefill_day = "soon"\n[routing]\nsize_bias_min = -4\nmem_guard_frac = 3\n')
            cfg = ColabConfig.load(path)
            self.assertEqual((cfg.refill_day, cfg.size_bias_min, cfg.mem_guard_frac), (None, 0.0, 1.0))

    def test_example_config_parses_with_the_documented_defaults_and_names_every_knob(self) -> None:
        example = Path(__file__).resolve().parent.parent / "docs/examples/colab.toml"
        cfg = ColabConfig.load(example)
        self.assertEqual((cfg.size_bias_min, cfg.size_bias_rss_mb, cfg.end_of_cycle_floor_cu, cfg.refill_day), (20.0, 6000.0, 50.0, None))
        text = example.read_text()
        for knob in (
            "size_bias_min", "size_bias_rss_mb", "size_bias_cu_margin", "size_bias_slot_wait_min", "mem_guard_frac",
            "end_of_cycle_floor_cu", "refill_day", "cu_per_hour_cpu", "cu_per_hour_gpu",
        ):
            with self.subTest(knob=knob):
                self.assertIn(knob, text)


if __name__ == "__main__":
    unittest.main()
