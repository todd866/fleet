"""Exercise the real verifier CLI and remote payload without Colab, elan or Lean."""
import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from fleet import colab, colab_pool
from tests.test_colab_lane import _track, _write
from tests.test_colab_pool import PoolCase, free_session

ROOT = Path(__file__).resolve().parents[1]
main = runpy.run_path(str(ROOT / "bin/colab-lean-verify"))["main"]
SCRIPT = (ROOT / "fleet/colab_lean_verify.py").read_text()
MODULE = "Unification.K41.Example"
SOURCE = "lean/mathlib/Unification/K41/Example.lean"


def output_archive(rc, log=None):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, value in (("exit_code", rc), ("run.log", log)):
            if value is not None:
                data = str(value).encode()
                member = tarfile.TarInfo("out/" + name)
                member.size = len(data)
                tf.addfile(member, io.BytesIO(data))
    return buf.getvalue()


class VerifierCLI(PoolCase):
    def setUp(self):
        super().setUp()
        # Run the detached pool bootstrap against this process's in-memory Colab backend.
        self.enterContext(mock.patch.object(
            colab_pool, "_launch_provision",
            side_effect=lambda cfg, cli, rec, fd: colab_pool._provision_boot(cfg, cli, dict(rec)),
        ))
        _write(self.lean, SOURCE, "theorem done : True := trivial\n")
        _write(self.lean, "lean/mathlib/lean-toolchain", "leanprover/lean4:v4.20.0\n")
        _track(self.lean, "lean/mathlib")
        subprocess.run(["git", "-C", str(self.lean), "commit", "-qm", "proof"], check=True)
        _write(self.lean, SOURCE, "changed\n")
        _write(self.lean, "lean/mathlib/untracked.lean")

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(colab.ColabConfig, "load", return_value=self.cfg),
              mock.patch.object(colab, "ColabCLI", return_value=self.cli),
              mock.patch("sys.stdout", out), mock.patch("sys.stderr", err)):
            rc = main([str(self.lean), "HEAD", *args])
        return rc, out.getvalue(), err.getvalue()

    def test_arguments_and_payload(self):
        with mock.patch.object(colab, "main", return_value=5) as run:
            self.assertEqual(main([".", "proof/branch", MODULE, "Unification.B"]), 5)
        args = run.call_args.args[0]
        self.assertIn("--prefer-pool", args)
        self.assertNotIn("--pool-fallback", args)
        self.assertEqual(args[args.index("--wait-timeout") + 1], "2400")
        self.assertEqual(args[:7], ["run", "--git-ref", "proof/branch", "--repo", str(Path.cwd()),
                                   "--allow", "lean/mathlib"])
        self.assertEqual(args[args.index("--") + 1:], ["python3", "-u", "-c", SCRIPT, MODULE, "Unification.B"])
        for text in ("propext", "Classical.choice", "Quot.sound", "sorryAx", "#print axioms", "AUDIT FAIL"):
            self.assertIn(text, SCRIPT)
        self.assertNotIn("/content/work", SCRIPT)

    def test_requires_branch_and_safe_modules(self):
        with mock.patch.object(colab, "main") as run, mock.patch("sys.stderr", io.StringIO()):
            for args in ([], ["."], [".", "HEAD"], [".", "", MODULE], [".", "HEAD", ".."],
                         [".", "HEAD", "A/B"], [".", "HEAD", "A\n#check False"], [".", "HEAD", "A;true"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as failure:
                    main(args)
                self.assertEqual(failure.exception.code, 2)
            run.assert_not_called()

    def test_dry_run_prints_exact_archive_and_script_offline(self):
        rc, out, err = self.invoke("--dry-run", MODULE)
        self.assertEqual(rc, 0, err)
        self.assertIn(SCRIPT, out)
        self.assertIn("    - " + SOURCE, out)
        self.assertIn("    - lean/mathlib/lean-toolchain", out)
        self.assertIn("upload:     2 file(s)", out)
        self.assertNotIn("untracked.lean", out)
        self.assertEqual(self.cli.calls, [])

    def test_ref_upload_still_refuses_sensitive_files(self):
        _write(self.lean, "lean/mathlib/.env", "sample\n")
        _track(self.lean, "lean/mathlib/.env")
        subprocess.run(["git", "-C", str(self.lean), "commit", "-qm", "private"], check=True)
        rc, _, err = self.invoke("--dry-run", MODULE)
        self.assertNotEqual(rc, 0)
        self.assertIn(".env", err)
        self.assertEqual(self.cli.calls, [])

    def test_low_balance_cannot_use_a_free_session(self):
        self._up(size=1)
        self.cli.balance = 0
        self.cli.calls.clear()
        rc, _, err = self.invoke(MODULE)
        self.assertNotEqual(rc, 0, err)
        self.assertNotIn("upload", self.cli.names())
        self.assertNotIn("new", self.cli.names())
        self.assertIsNotNone(free_session(self.cfg))

    def test_warm_and_cold_run_stream_failure_and_release_session(self):
        original = self.cli.exec_code

        def execute(session, code, **kwargs):
            if "JOB FINISHED exit_code=" in code:
                self.cli.return_tar[session] = archive
                return colab.CmdResult(0, "AUDIT FAIL: unknown name or sorry\nJOB FINISHED exit_code=5\n", "")
            return original(session, code, **kwargs)

        archive = output_archive(5)
        for warm in (False, True):
            if warm:
                self._up(size=1)
            self.cli.calls.clear()
            with self.subTest(warm=warm), mock.patch.object(self.cli, "exec_code", execute):
                rc, out, err = self.invoke(MODULE)
                self.assertEqual(rc, 5, (out, err))
                self.assertIn("AUDIT FAIL: unknown name or sorry", out)
                self.assertEqual("new" in self.cli.names(), not warm, err)
                self.assertIn("colab-run run: ran on warm pool session pool-1", err)
                self.assertNotIn("stop", self.cli.names())
                tree = self.cli.trees[self.cli.job_cfg["work_root"]]
                self.assertEqual(tree[SOURCE], b"theorem done : True := trivial\n")
                self.assertEqual(set(tree), {SOURCE, "lean/mathlib/lean-toolchain"})
                if warm:
                    self.assertIn("colab-run run: ran on warm pool session", err)
                    self.assertIsNone(self.cli.job_cfg["cached_build"])
                    self.assertIsNone(self.cli.job_cfg["staged_packages"])
                    self.assertFalse(self.cli.job_cfg["job"].get("bootstrap_steps"))
                    self.assertEqual(free_session(self.cfg)["id"], "pool-1")
                    self.assertNotIn("stop", self.cli.names())

    def interrupted_run(self, archive, status, *, alive=False, dedicated=False):
        original = self.cli.exec_code
        watch = colab.watch_job
        delays = []

        def execute(session, code, **kwargs):
            if "JOB FINISHED exit_code=" in code:
                self.cli.return_tar[session] = archive
                if alive:
                    return colab.CmdResult(0, colab.WATCH_POLL_ALIVE + "\n", "")
                return colab.CmdResult(124, "partial log\n", "probe timed out", timed_out=True)
            if "state=finished exit_code=" in code:
                return status()
            return original(session, code, **kwargs)

        def timed_watch(*args, **kwargs):
            start = kwargs["deadline"] - 2400
            return watch(*args, **kwargs, sleep_fn=delays.append, monotonic_fn=lambda: start + sum(delays))

        with (mock.patch.object(self.cli, "exec_code", execute),
              mock.patch.object(colab, "watch_job", timed_watch)):
            options = ["--pool-fallback", "dedicated"] if dedicated else []
            rc, out, err = self.invoke(*options, MODULE)
        return rc, out, err, delays

    def test_waits_for_numeric_exit_and_recovers_full_audit_from_log(self):
        self._up(size=1)
        self.cli.calls.clear()
        status = mock.Mock(side_effect=[
            colab.CmdResult(124, "state=finished exit_code=9\n", "", timed_out=True),
            colab.CmdResult(0, "state=running\n--- run.log tail ---\nstate=finished exit_code=9\n", ""),
            colab.CmdResult(0, "state=finished exit_code=unknown\n", ""),
            colab.CmdResult(0, "state=finished exit_code=0\n--- run.log tail ---\nAUDIT OK: 2 declarations\n", ""),
        ])
        log = "partial log\nAUDIT OK: 1 declarations\n" + "progress\n" * 25 + "AUDIT OK: 2 declarations\n"
        rc, out, err, delays = self.interrupted_run(output_archive(0, log), status)
        self.assertEqual(rc, 0, (out, err))
        self.assertEqual(delays, [2, 4, 8])
        self.assertEqual(out.count("partial log"), 1)
        self.assertEqual(out.count("AUDIT OK:"), 2)
        self.assertIn("finished=True exit_code=0", out)
        self.assertEqual(self.cli.names().count("exec:launch"), 1)
        self.assertNotIn("stop", self.cli.names())
        self.assertEqual(free_session(self.cfg)["id"], "pool-1")

    def test_busy_pool_grows_by_one_and_verifier_never_starts_a_dedicated_session(self):
        self._up(size=1)
        busy = colab_pool.claim_session(self.cfg)
        self.addCleanup(colab_pool.release, busy)
        self.cli.calls.clear()
        status = mock.Mock(return_value=colab.CmdResult(0, "state=finished exit_code=0\n", ""))
        rc, out, err, _ = self.interrupted_run(output_archive(0, "AUDIT OK: 2 declarations\n"), status)
        self.assertEqual(rc, 0, (out, err))
        self.assertIn("ran on warm pool session pool-2", err)
        self.assertEqual([call[1] for call in self.cli.calls if call[0] == "new"], ["pool-2"])
        self.assertEqual(self.cli.alive, {"pool-1", "pool-2"})
        self.assertFalse(colab_pool._queued(self.cfg))

    def test_full_pool_expires_without_launch_or_fallback(self):
        self._up(size=1)
        busy = colab_pool.claim_session(self.cfg)
        self.addCleanup(colab_pool.release, busy)
        colab.save_manifest(self.state, "other", {"session": "other", "status": "running"})
        self.cli.calls.clear()
        with (mock.patch("time.monotonic", return_value=0) as clock,
              mock.patch("time.sleep", side_effect=lambda _: setattr(clock, "return_value", 2400))):
            rc, out, err = self.invoke(MODULE)
        self.assertNotEqual(rc, 0, (out, err))
        self.assertIn("2400s", err)
        self.assertIn("max_runtimes=2", err)
        self.assertNotIn("new", self.cli.names())
        self.assertNotIn("upload", self.cli.names())
        self.assertFalse(colab_pool._queued(self.cfg))

    def test_interrupted_failures_propagate_and_stop_dedicated_session(self):
        for code, line, expected in ((5, "AUDIT FAIL: unknown name or sorry", 5),
                                     (3, MODULE + " build rc=17 error: broken", 3),
                                     (0, "AUDIT FAIL: extra axioms", 1),
                                     (0, MODULE + " build rc=17 error: broken", 1)):
            with self.subTest(code=code, line=line):
                self.cli.calls.clear()
                status = mock.Mock(return_value=colab.CmdResult(0, f"state=finished exit_code={code}\n", ""))
                rc, out, err, _ = self.interrupted_run(output_archive(code, line + "\n"), status, dedicated=True)
                self.assertEqual(rc, expected, (out, err))
                self.assertIn(line, out)
                self.assertEqual(self.cli.names().count("stop"), 1)

    def test_pool_collection_during_probe_recovers_from_manifest(self):
        self._up(size=1)
        self.cli.calls.clear()

        def collect():
            colab.fetch_job("collected", self.cfg, self.cli)
            return colab.CmdResult(124, "", "", timed_out=True)

        with mock.patch.object(colab, "generate_job_id", return_value="collected"):
            archive = output_archive(6, "AUDIT FAIL: extra axioms: Custom\n")
            rc, out, err, delays = self.interrupted_run(archive, collect)
        self.assertEqual(rc, 6, (out, err))
        self.assertIn("AUDIT FAIL: extra axioms: Custom", out)
        self.assertEqual(delays, [2])
        self.assertEqual(self.cli.names().count("download"), 1)
        self.assertEqual(free_session(self.cfg)["id"], "pool-1")

    def test_deadline_preserves_unresolved_session(self):
        for alive in (False, True):
            with self.subTest(alive=alive):
                self.cli.calls.clear()
                status = mock.Mock(return_value=colab.CmdResult(124, "", "", timed_out=True))
                rc, out, err, delays = self.interrupted_run(output_archive(None, "running\n"), status, alive=alive)
                self.assertNotEqual(rc, 0, (out, err))
                self.assertEqual(sum(delays), 2400)
                self.assertLessEqual(max(delays), 30)
                self.assertIn("no confirmed exit", err)
                self.assertNotIn("stop", self.cli.names())
                if not alive:
                    self.assertNotIn("download", self.cli.names())


class SetupLakeCacheTests(unittest.TestCase):
    def test_setup_clears_inherited_lake_artifact_cache(self):
        from fleet.colab_lean_verify import setup

        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as root:
            os.chdir(root)
            Path("lean-toolchain").write_text("leanprover/lean4:v4.20.0\n")
            home = Path(tempfile.mkdtemp())
            elan = home / ".elan" / "bin"
            elan.mkdir(parents=True)
            (elan / "elan").write_text("#!/bin/sh\necho leanprover/lean4:v4.20.0\n")
            (elan / "elan").chmod(0o755)
            with mock.patch.dict(
                os.environ,
                {
                    "LAKE_ARTIFACT_CACHE": "true",
                    "LAKE_CACHE_DIR": "/content/lake-cache",
                    "HOME": str(home),
                    "PATH": "/usr/bin:/bin",
                },
                clear=True,
            ):
                with mock.patch("subprocess.check_output", return_value="leanprover/lean4:v4.20.0\n"):
                    with mock.patch("subprocess.run"):
                        setup()
                self.assertEqual(os.environ["LAKE_ARTIFACT_CACHE"], "false")
                self.assertNotIn("LAKE_CACHE_DIR", os.environ)

    def test_dedicated_runtime_script_switches_the_cache_off(self):
        from fleet.colab import REMOTE_LAUNCH_TEMPLATE
        self.assertIn('env["LAKE_ARTIFACT_CACHE"] = "false"', REMOTE_LAUNCH_TEMPLATE)
        self.assertIn('env.pop("LAKE_CACHE_DIR", None)', REMOTE_LAUNCH_TEMPLATE)


class RemoteJob(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.trace = self.home / "trace"
        _write(self.home, ".elan/bin/elan", """#!/bin/sh
echo "elan $*" >> "$HOME/trace"
case "$2" in
    list) if test -f "$HOME/installed"; then cat "$HOME/installed"; fi ;;
    install) echo "$3" > "$HOME/installed" ;;
    *) exit 1 ;;
esac
""").chmod(0o755)
        _write(self.home, ".elan/bin/lake", """#!/bin/sh
echo "lake $*" >> "$HOME/trace"
case "$*" in
    "exe cache get") mkdir -p .lake/packages/mathlib; exit "$CACHE_RC" ;;
    "build Unification.Bad") echo 'error: broken'; exit 17 ;;
    build*) echo built ;;
    "env lean --stdin") cat >> "$HOME/trace"; echo "$RESULT"; exit "$LEAN_RC" ;;
    *) exit 1 ;;
esac
""").chmod(0o755)

    def job(self, result, *modules, lean_rc=0, cache_rc=0, pin="a"):
        root = Path(tempfile.mkdtemp(dir=self.home))
        _write(root, "lean/mathlib/lean-toolchain", "leanprover/lean4:v4.20.0\n")
        _write(root, "lean/mathlib/lake-manifest.json", pin)
        _write(root, "lean/mathlib/Unification/Bad.lean")
        _write(root, SOURCE, """namespace Outer
noncomputable section
namespace K41
@[simp] protected theorem one : True := trivial
private lemma hidden : True := trivial
end K41
end
lemma _root_.two : True := trivial
end Outer
""")
        return subprocess.run([sys.executable, "-u", "-c", SCRIPT, *(modules or [MODULE])],
                              cwd=root, capture_output=True, text=True, timeout=10,
                              env=dict(HOME=str(self.home), PATH=f"{self.home}/bin:/usr/bin:/bin", RESULT=result,
                                       LEAN_RC=str(lean_rc), CACHE_RC=str(cache_rc)))

    def test_cold_install_uses_the_branch_pin_without_changing_the_default(self):
        (self.home / ".elan/bin/elan").rename(self.home / "mock-elan")
        _write(self.home, "bin/curl", """#!/bin/sh
echo "fetch $*" >> "$HOME/trace"
cat <<'INSTALL'
echo "install $*" >> "$HOME/trace"
mv "$HOME/mock-elan" "$HOME/.elan/bin/elan"
INSTALL
""").chmod(0o755)
        job = self.job("does not depend on any axioms\n" * 2)
        self.assertEqual(job.returncode, 0, job.stderr)
        trace = self.trace.read_text()
        self.assertIn("elan-init.sh", trace)
        self.assertIn("--default-toolchain none", trace)
        self.assertIn("elan toolchain install leanprover/lean4:v4.20.0", trace)
        self.assertNotIn("elan default", trace)

    def test_names_and_warm_dependencies_across_work_directories(self):
        output = "'one' depends on axioms: [propext,\n Classical.choice, Quot.sound\n]\n" \
                 "'two' does not depend on any axioms"
        for pin in ("a", "a", "b"):
            job = self.job(output, pin=pin)
            self.assertEqual(job.returncode, 0, job.stderr + job.stdout)
            self.assertIn(MODULE + " build rc=0 built", job.stdout)
            self.assertIn("AUDIT OK: 2 declarations", job.stdout)
        trace = self.trace.read_text()
        self.assertEqual(trace.count("elan toolchain install leanprover/lean4:v4.20.0"), 1)
        self.assertEqual(trace.count("lake exe cache get"), 2)
        self.assertEqual(trace.count(f"import {MODULE}\n#print axioms Outer.K41.one\n#print axioms two\n"), 3)
        self.assertNotIn("hidden", trace)

    def test_failures(self):
        ok = "does not depend on any axioms\n"
        for result, rc, reason in (("", 4, "no declaration"), (ok + "unknown constant 'two'", 5, "unknown"),
                                   (ok + "depends on axioms: [sorryAx]", 5, "sorry"),
                                   (ok + "depends on axioms: [propext, Custom]", 6, "extra axioms: Custom"),
                                   (ok, 4, "audited 1 of 2")):
            with self.subTest(result=result):
                job = self.job(result)
                self.assertEqual(job.returncode, rc, job.stderr + job.stdout)
                self.assertIn("AUDIT FAIL:", job.stdout)
                self.assertIn(reason, job.stdout)
        self.assertNotEqual(self.job(ok * 2, lean_rc=1).returncode, 0)

    def test_cache_failure_is_retried_before_any_build(self):
        self.assertNotEqual(self.job("", cache_rc=1).returncode, 0)
        self.assertNotIn("lake build", self.trace.read_text())
        self.assertEqual(self.job("does not depend on any axioms\n" * 2).returncode, 0)
        self.assertEqual(self.trace.read_text().count("lake exe cache get"), 2)

    def test_failed_module_cannot_be_hidden_by_later_success(self):
        job = self.job("does not depend on any axioms\n" * 2, "Unification.Missing", "Unification.Bad", MODULE)
        self.assertEqual(job.returncode, 3)
        self.assertIn("AUDIT FAIL: no source file Unification/Missing.lean", job.stdout)
        self.assertIn("Unification.Bad build rc=17 error: broken", job.stdout)
        self.assertIn("AUDIT OK: 2 declarations", job.stdout)


class DeclarationCommentTests(unittest.TestCase):
    def test_docstring_line_starting_with_theorem_is_not_a_declaration(self):
        import importlib.util
        import tempfile
        spec = importlib.util.spec_from_file_location("clv", Path(__file__).resolve().parents[1] / "fleet/colab_lean_verify.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "M.lean"
            src.write_text("namespace A\n/-- The bound.\ntheorem does not assume it. -/\ntheorem real : True := trivial\n"
                           "/- block\n/- nested -/\ntheorem hidden : True := trivial\n-/\nend A\n")
            self.assertEqual(list(mod.declarations(src)), ["A.real"])
