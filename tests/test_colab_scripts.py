"""Tests for shell scripts run by path (``bash run_study.sh``) in the Colab eligibility classifier.

Owner, 11 Dec 2026: the week's largest jobs on the primary Mac after ``uv run python`` were
``bash run_study.sh`` (69 h) and ``bash rate_matched_all.sh`` (47 h), and the classifier
refused them: "shell execution without -c". A script is eligible when it is in what the job
uploads and every command in it passes the rules a ``bash -c`` command passes.
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from fleet.colab import ColabConfig
from fleet.colab_auto import detect_bootstrap_steps, prepare_auto_bundle
from fleet.colab_eligible import classify, command_path_values, script_invocation, script_runtime_env
from fleet.colab_guard import UploadGuardError
from fleet.shell_script import ScriptSyntaxError, parse_shell_script

from tests.test_colab_lane import _init_git_repo, _track, _write

STUDY = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
OUT=${1:-results}
mkdir -p "$OUT"
for seed in 0 1 2; do
  uv run python -I surrogate.py "$seed" "$OUT/out.jsonl" 640
done
python3 rate_matched_all.py --out "$OUT/rates.csv" 2>&1 | tee "$OUT/run.log"
echo "done"
"""


class ScriptReaderTests(unittest.TestCase):
    """``fleet.shell_script`` reads commands and refuses what it cannot follow."""

    def test_reads_commands_with_their_lines_and_files(self) -> None:
        parsed = parse_shell_script(STUDY)
        self.assertEqual(
            [c.words[0] for c in parsed.commands if c.words][:6],
            ["set", "cd", "dirname", "OUT=${1:-results}", "mkdir", "uv"],
        )
        self.assertEqual(parsed.commands[1].line, 3)
        self.assertTrue(any(c.words[:5] == ["uv", "run", "python", "-I", "surrogate.py"] for c in parsed.commands))
        self.assertEqual([c.words for c in parsed.commands if c.words[:1] == ["tee"]], [["tee", "$OUT/run.log"]])
        # 2>&1 duplicates a descriptor: it names no file
        self.assertEqual([c.redirects for c in parsed.commands if c.words[:1] == ["python3"]], [[]])

    def test_compound_commands_and_functions_are_read(self) -> None:
        src = (
            'run() { local n=$1; python3 x.py "$n"; }\n'
            "if [ -f lakefile.toml ]; then lake build 2>&1 | tee build.log; fi\n"
            'for ((i=0; i<3; i++)); do cargo test "$i"; done\n'
            'case "$1" in (+|-) echo sign ;; *.csv) cat "$1" ;; esac\n'
            'while read -r line; do echo "$line"; done < inputs.txt\n'
            'arr=(a b c); echo `date` "$(nproc)" "$((1 + 2))"\n'
        )
        parsed = parse_shell_script(src)
        names = [c.words[0] for c in parsed.commands if c.words]
        for name in ("python3", "lake", "tee", "cargo", "echo", "cat", "date", "nproc"):
            self.assertIn(name, names)
        self.assertEqual(parsed.functions, ["run"])
        self.assertEqual([c.redirects for c in parsed.commands if not c.words], [["inputs.txt"]])

    def test_reserved_words_only_count_where_a_command_starts(self) -> None:
        parsed = parse_shell_script("echo done then fi\n")
        self.assertEqual([c.words for c in parsed.commands], [["echo", "done", "then", "fi"]])

    def test_quotes_keep_operators_inside_a_word(self) -> None:
        parsed = parse_shell_script("grep 'a;b' file\nprintf \"%s\\n\" \"x | y\"\n")
        self.assertEqual([c.words for c in parsed.commands][0], ["grep", "a;b", "file"])

    def test_what_cannot_be_followed_is_an_error_naming_the_line(self) -> None:
        cases = {
            "awk <<EOF\n{print}\nEOF\n": "heredoc",
            "diff <(sort a) <(sort b)\n": "process substitution",
            "echo ${x:-$(ssh host)}\n": "parameter expansion holding a command",
            "echo $(( $(ssh host) + 1 ))\n": "arithmetic holding a command",
            "echo 'unterminated\n": "unterminated single quote",
            "echo \"unterminated\n": "unterminated double quote",
            "echo $(date\n": "unterminated $(",
            "if true then echo; fi\n": None,
        }
        for src, expected in cases.items():
            with self.subTest(src=src):
                with self.assertRaises(ScriptSyntaxError) as ctx:
                    parse_shell_script(src)
                if expected:
                    self.assertIn(expected, str(ctx.exception))

    def test_a_data_heredoc_is_not_parsed_and_an_interpreter_heredoc_is_its_input(self) -> None:
        data = parse_shell_script("cat <<EOF\nssh host\n$(date)\nEOF\necho after\n")
        cat = next(c for c in data.commands if c.words[:1] == ["cat"])
        self.assertEqual(cat.inputs, [])
        self.assertEqual([c.words[0] for c in data.commands if c.words], ["cat", "echo"])
        fed = parse_shell_script("python3 - <<'PY'\nprint(1)\nPY\n")
        self.assertEqual(fed.commands[0].words[:2], ["python3", "-"])
        self.assertEqual(fed.commands[0].inputs, [("python", "print(1)\n")])
        shell = parse_shell_script("bash <<'SH'\nssh host\nSH\n")
        self.assertEqual([c.words for c in shell.commands], [["ssh", "host"]])
        indented = parse_shell_script("cat <<-EOF\n\thello\nEOF\n")
        self.assertEqual(indented.commands[0].words, ["cat"])

    def test_control_characters_and_size_are_refused(self) -> None:
        with self.assertRaises(ScriptSyntaxError):
            parse_shell_script("echo a\x00b\n")
        with self.assertRaises(ScriptSyntaxError):
            parse_shell_script("echo a\x01b\n")
        with self.assertRaises(ScriptSyntaxError):
            parse_shell_script("echo x\n" * 40000)

    def test_newlines_are_allowed_where_bash_allows_them(self) -> None:
        for src in ("for x in a b c\n do echo\ndone\n", "a &&\n  b\n", "if true\nthen\n  echo\nfi\n"):
            with self.subTest(src=src):
                self.assertTrue(parse_shell_script(src).commands)

    def test_ansi_c_escapes_are_decoded_so_a_name_cannot_hide(self) -> None:
        # $'\x73sh' is `ssh` written in hex
        parsed = parse_shell_script("$'\\x73sh' host\n")
        self.assertEqual(parsed.commands[0].words[0], "ssh")


class ScriptEligibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name).resolve()
        self.home = self.base / "home"
        (self.home / "Projects").mkdir(parents=True)
        (self.home / ".local" / "state").mkdir(parents=True)
        self.env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        self.cfg = ColabConfig(state_dir=self.base / "colab-state", auto_enabled=True)
        self.repo = self.home / "Projects" / "study"
        _init_git_repo(self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _repo_with(self, files: dict[str, str], *, track: tuple[str, ...] | None = None) -> Path:
        for rel, text in files.items():
            _write(self.repo, rel, text)
        _track(self.repo, *(track if track is not None else tuple(files)))
        return self.repo

    def _why(self, cmd: list[str], cwd: Path | None = None, cfg: ColabConfig | None = None) -> str:
        eligible, reason, _tc = classify(cmd, cwd or self.repo, self.env, config=cfg or self.cfg)
        return reason if not eligible else f"ELIGIBLE: {reason}"

    def test_a_tracked_script_whose_commands_pass_is_eligible(self) -> None:
        self._repo_with({"run_study.sh": STUDY, "surrogate.py": "print(1)\n", "rate_matched_all.py": "print(2)\n"})
        eligible, reason, toolchain = classify(["bash", "run_study.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(eligible, reason)
        self.assertEqual(toolchain, {"python", "uv"})
        self.assertIn("script run_study.sh", reason)
        for cmd in (["sh", "run_study.sh"], ["zsh", "run_study.sh"], ["/bin/bash", "run_study.sh", "--fast"],
                    ["nice", "-n", "10", "bash", "run_study.sh"], ["bash", "-euo", "pipefail", "run_study.sh"],
                    ["bash", "--", "run_study.sh"]):
            with self.subTest(cmd=cmd):
                ok, why, _ = classify(cmd, self.repo, self.env, config=self.cfg)
                self.assertTrue(ok, why)

    def test_glue_commands_are_allowed_and_only_compute_counts(self) -> None:
        self._repo_with(
            {
                "s.sh": (
                    "set -e\nmkdir -p out\nrm -rf out/*\nexport PYTHONPATH=src\n"
                    "command -v uv\npip install -q -r requirements.txt\nuv sync\nnpm ci\n"
                    "timeout 600 lake build\n"
                ),
                "requirements.txt": "numpy\n",
            }
        )
        ok, why, tc = classify(["bash", "s.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"lean"})

    def test_the_same_rules_as_bash_c_apply_to_every_line(self) -> None:
        cases = {
            "lake build\ngh pr list\n": "network/publishing command: gh",
            "lake build\nssh worker 'ls'\n": "network/publishing command: ssh",
            "lake build\ncurl -s https://internal.example.org/x.csv\n": "non-package",
            "lake build\ngit push origin main\n": "git",
            "lake build\ngit status\n": "git",
            "lake build\npsql mydb\n": "database",
            "lake build\ndocker build .\n": "database/container",
            "lake build\nnpm publish\n": "network/publishing command: npm publish",
            "lake build\ncargo publish\n": "network/publishing command: cargo publish",
            "lake build\nopen out.pdf\n": "macOS-only",
            "lake build\necho $(osascript -e 1)\n": "macOS-only",
            "lake build\nrclone sync out remote:bucket\n": "network/publishing command: rclone",
            "lake build\naws s3 cp out s3://bucket\n": "network/publishing command: aws",
            "lake build\n.venv/bin/python x.py\n": "virtual-environment",
            "lake build\nuv publish\n": "network/publishing command: uv publish",
            "lake build\nbash deploy.sh\n": "shell execution without -c",
            "lake build\n./build.sh\n": "program by path",
            "lake build\neval \"$CMD\"\n": "cannot be read",
            "lake build\nfind . -name x -exec rm {} \\;\n": "find -exec",
            "lake build\ncat a | xargs rm\n": "xargs",
            "lake build > /Volumes/drive/out.log\n": "forbidden path",
            "OUT=~/Desktop/x\nlake build\n": "forbidden path",
            "lake build\nexport DATA=$HOME/Projects\n": "outside",
            "lake build\ntrap 'ssh h' EXIT\n": "cannot be read",
        }
        for script, expected in cases.items():
            with self.subTest(script=script):
                _write(self.repo, "s.sh", script)
                _track(self.repo, "s.sh")
                why = self._why(["bash", "s.sh"])
                self.assertNotIn("ELIGIBLE", why)
                self.assertIn(expected, why)
                self.assertIn("s.sh", why)

    def test_deny_tools_reaches_into_a_script(self) -> None:
        self._repo_with({"s.sh": "python3 x.py\nmake test\n"})
        cfg = ColabConfig(state_dir=self.base / "s", auto_deny_tools=("make",))
        self.assertIn("deny_tools", self._why(["bash", "s.sh"], cfg=cfg))

    def test_a_command_of_the_script_is_still_checked_inside_a_function_or_loop(self) -> None:
        self._repo_with({"s.sh": "run() {\n  for f in a b; do\n    open \"$f\"\n  done\n}\npython3 x.py\n"})
        self.assertIn("macOS-only", self._why(["bash", "s.sh"]))

    def test_what_cannot_be_parsed_stays_local_with_the_reason(self) -> None:
        cases = {
            "awk <<'EOF'\n{print}\nEOF\npython3 x.py\n": "heredoc",
            "python3 x.py <(cat list.txt)\n": "process substitution",
            "python3 x.py ${CFG:-$(hostname)}\n": "cannot be parsed",
            "python3 x.py\nif true then echo; fi\n": "cannot be parsed",
        }
        for script, expected in cases.items():
            with self.subTest(script=script):
                _write(self.repo, "s.sh", script)
                _track(self.repo, "s.sh")
                why = self._why(["bash", "s.sh"])
                self.assertIn("s.sh cannot be parsed", why)
                self.assertIn(expected, why)

    def test_script_must_be_in_what_the_job_uploads(self) -> None:
        _write(self.repo, "s.sh", "lake build\n")
        untracked = self._why(["bash", "s.sh"])
        self.assertIn("not tracked", untracked)
        self.assertIn("commit or stage", untracked)

        _track(self.repo, "s.sh")
        self.assertNotIn("local", self._why(["bash", "s.sh"]).split(";")[0])

        # in the worktree but outside the project's subtree: the scope widens to hold it.
        # (The script starts in the job's directory, so `cd ../tool` from here would leave it.)
        _write(self.repo, "tool/lakefile.toml", "name = 'tool'\n")
        _write(self.repo, "scripts/helper.sh", "lake build\n")
        _track(self.repo, "tool/lakefile.toml", "scripts/helper.sh")
        ok, why, _ = classify(["bash", "../scripts/helper.sh"], self.repo / "tool", self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertIn("scripts/helper.sh", why)
        _write(self.repo, "scripts/helper.sh", "cd ../tool && lake build\n")
        self.assertIn("cd leaves the job's directory", self._why(["bash", "../scripts/helper.sh"], cwd=self.repo / "tool"))

        # outside the worktree altogether: the argument rule refuses it first
        outside = self.base / "elsewhere"
        outside.mkdir()
        (outside / "s.sh").write_text("lake build\n")
        self.assertIn("local path outside worktree", self._why(["bash", str(outside / "s.sh")]))

        # a secret-named script would be dropped from the bundle
        _write(self.repo, ".env.sh", "lake build\n")
        _track(self.repo, ".env.sh")
        self.assertIn("dropped from the upload", self._why(["bash", ".env.sh"]))

    def test_a_sourced_file_is_read_and_must_be_in_the_upload(self) -> None:
        _write(self.repo, "common.sh", "SEEDS=(0 1 2)\n")
        _write(self.repo, "s.sh", "source common.sh\npython3 x.py\n")
        _track(self.repo, "s.sh")
        self.assertIn("sources a file outside the upload scope: common.sh (untracked", self._why(["bash", "s.sh"]))

        _track(self.repo, "common.sh")
        self.assertNotIn("local", self._why(["bash", "s.sh"]).split(";")[0])

        # what the sourced file runs is checked too
        _write(self.repo, "common.sh", "scp out.csv worker:/tmp/\n")
        self.assertIn("network/publishing command: scp", self._why(["bash", "s.sh"]))

        _write(self.repo, "common.sh", "lake build\n")
        lib = self.home / "Projects" / "lib.sh"
        lib.write_text("lake build\n")
        _write(self.repo, "s.sh", ". ../lib.sh\npython3 x.py\n")
        why = self._why(["bash", "s.sh"])
        self.assertIn("s.sh sources a file outside the upload scope: ../lib.sh", why)
        self.assertNotIn("untracked", why)
        _write(self.repo, "s.sh", ". \"$LIB\"\npython3 x.py\n")
        self.assertIn("sources a path this cannot follow", self._why(["bash", "s.sh"]))

    def test_cd_must_stay_inside_and_be_followable(self) -> None:
        self._repo_with({"s.sh": "cd sims\nlake build\n"})
        self.assertNotIn("local", self._why(["bash", "s.sh"]).split(";")[0])
        self._repo_with({"s.sh": "cd ../../..\nlake build\n"})
        self.assertIn("cd leaves the job's directory", self._why(["bash", "s.sh"]))
        self._repo_with({"s.sh": "cd \"$WORK\"\nlake build\n"})
        self.assertIn("cd to a path this cannot follow", self._why(["bash", "s.sh"]))
        self._repo_with({"s.sh": "cd /Volumes/drive\nlake build\n"})
        self.assertIn("forbidden path", self._why(["bash", "s.sh"]))
        self._repo_with({"s.sh": "cd \"$HOME\"\nlake build\n"})
        self.assertIn("outside", self._why(["bash", "s.sh"]))

    def test_a_directory_the_script_holds_in_a_variable_is_followed(self) -> None:
        # The common idiom: resolve the script's own directory, then cd to it.
        self._repo_with(
            {
                "lakefile.toml": 'name = "study"\n',
                "scripts/s.sh": (
                    'ROOT="$(cd "$(dirname "$0")/.." && pwd)"\n'
                    'cd "$ROOT"\n'
                    "SUB=scripts\n"
                    'for d in "${SUB}/a" "$ROOT/b"; do mkdir -p "$d"; done\n'
                    'cd "${SUB:-other}"\n'
                    "lake build\n"
                ),
            }
        )
        ok, why, _ = classify(["bash", "scripts/s.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)

        # A variable given somewhere this cannot follow makes the cd unfollowable: an argument,
        # the environment, or a command whose output is not a directory this can see.
        for script in (
            "ROOT=\"$1\"\ncd \"$ROOT\"\nlake build\n",
            "OUT=${OUT:-out}\ncd \"$OUT\"\nlake build\n",
            "ROOT=\"$(pwd)\"\ncd \"$ROOT\"\nlake build\n",
        ):
            with self.subTest(script=script):
                _write(self.repo, "scripts/s.sh", script)
                _track(self.repo, "scripts/s.sh")
                self.assertIn("cd to a path this cannot follow", self._why(["bash", "scripts/s.sh"]))
        # ... and one that climbs out of the job's directory
        _write(self.repo, "scripts/s.sh", "ROOT=../..\ncd \"$ROOT\"\nlake build\n")
        self.assertIn("cd leaves the job's directory", self._why(["bash", "scripts/s.sh"]))

    def test_a_command_name_taken_from_a_variable_is_refused(self) -> None:
        self._repo_with({"s.sh": "for cand in a b; do\n  $cand -c 'print(1)'\ndone\nlake build\n"})
        self.assertIn("command name is not a literal: $cand", self._why(["bash", "s.sh"]))

    def test_one_assignment_of_an_absolute_python_is_python3(self) -> None:
        framework = "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3"
        homebrew = "/opt/homebrew/bin/python3"
        self._repo_with({
            "run_study.sh": (
                f'PY="${{SIM_DELTA_PYTHON:-{framework}}}"\n'
                '"$PY" -m sim_delta.estimate\n'
            ),
        })
        ok, why, tc = classify(["bash", "run_study.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"python"})
        overrides, fix = script_runtime_env(["bash", "run_study.sh"], self.repo, self.home, self.cfg)
        self.assertEqual(overrides, {"SIM_DELTA_PYTHON": "python3"})
        self.assertEqual(fix, {})
        self._repo_with({"s.sh": f"PY={homebrew}\n\"$PY\" -c 'print(1)'\n"})
        ok, why, tc = classify(["bash", "s.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        overrides, fix = script_runtime_env(["bash", "s.sh"], self.repo, self.home, self.cfg)
        self.assertEqual(overrides, {})
        self.assertEqual(fix, {"PY": homebrew})
        # A conditional assignment, or a second one, stays unresolved.
        for script in (
            f"if true; then PY={homebrew}; fi\n\"$PY\" -c 'print(1)'\n",
            f"PY={homebrew}\nPY={homebrew}\n\"$PY\" -c 'print(1)'\n",
        ):
            self._repo_with({"s.sh": script})
            self.assertIn("command name is not a literal", self._why(["bash", "s.sh"]))
        # A venv inside the upload stays a venv.
        inside = self.repo / ".venv" / "bin" / "python3"
        self._repo_with({"s.sh": f"PY={inside}\n\"$PY\" -c 'print(1)'\n"})
        self.assertIn("virtual-environment", self._why(["bash", "s.sh"]))

    def test_a_cat_heredoc_is_data_and_a_python_heredoc_is_python(self) -> None:
        self._repo_with({
            "s.sh": "cat <<EOF\nssh host\ncurl https://example.test/x\nEOF\nlake build\n",
        })
        ok, why, tc = classify(["bash", "s.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"lean"})
        self._repo_with({"s.sh": "python3 - <<'PY'\nprint(1)\nPY\n"})
        ok, why, tc = classify(["bash", "s.sh"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"python"})
        # A download elsewhere in the script is still refused. The heredoc is not why.
        self._repo_with({
            "s.sh": "cat <<EOF\nusage\nEOF\ncurl -fsSL https://example.test/data.csv -o data.csv\npython3 x.py\n",
            "x.py": "print(1)\n",
        })
        self.assertIn("non-package", self._why(["bash", "s.sh"]))
        self._repo_with({"s.sh": "bash <<'SH'\nssh host\nSH\nlake build\n"})
        self.assertIn("network/publishing command: ssh", self._why(["bash", "s.sh"]))

    def test_a_script_with_no_compute_command_is_not_eligible(self) -> None:
        self._repo_with({"s.sh": "echo hello > out.txt\n"})
        self.assertIn("no eligible compute command", self._why(["bash", "s.sh"]))

    def test_shell_flags_and_missing_script_are_refused_with_a_reason(self) -> None:
        self._repo_with({"s.sh": "lake build\n"})
        for cmd, expected in (
            (["bash", "-l", "s.sh"], "shell flag -l"),
            (["bash", "--login", "s.sh"], "cannot account for"),
            (["bash", "-s"], "shell flag -s"),
            (["zsh", "-i", "s.sh"], "shell flag -i"),
            (["bash", "missing.sh"], "not tracked"),
        ):
            with self.subTest(cmd=cmd):
                self.assertIn(expected, self._why(cmd))

    def test_bash_c_snippets_are_read_as_before(self) -> None:
        self.assertIsNone(script_invocation(["bash", "-c", "lake build"]))
        self.assertIsNotNone(script_invocation(["bash", "s.sh"]))
        self._repo_with({"x.py": "print(1)\n"})
        self.assertIn("macOS-only", self._why(["bash", "-c", "lake build && open x"]))
        ok, why, _ = classify(["zsh", "-c", "lake build"], self.repo, self.env, config=self.cfg)
        self.assertTrue(ok, why)

    def test_state_directory_job_with_a_script(self) -> None:
        job = self.home / ".local" / "state" / "sim-job"
        _write(job, "s.sh", "source lib.sh\nuv run python main.py --out out.jsonl\n")
        _write(job, "lib.sh", "MODE=${MODE:-fast}\n")
        _write(job, "main.py", "print(1)\n")
        ok, why, tc = classify(["bash", "s.sh"], job, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertEqual(tc, {"python", "uv"})

        _write(job, "s.sh", "uv run python main.py --out ../other/out.jsonl\n")
        self.assertIn("outside", self._why(["bash", "s.sh"], cwd=job))
        _write(job, "s.sh", "cd ..\nuv run python main.py\n")
        self.assertIn("cd leaves", self._why(["bash", "s.sh"], cwd=job))

    def test_scope_widens_for_a_path_the_script_names_and_packing_agrees(self) -> None:
        _write(self.repo, "tool/lakefile.toml", "name = 'tool'\n")
        _write(self.repo, "tool/main.py", "print(1)\n")
        _write(self.repo, "data/inputs.csv", "a,b\n")
        _write(self.repo, "tool/s.sh", "python3 main.py ../data/inputs.csv\n")
        _track(self.repo, "tool/lakefile.toml", "tool/main.py", "tool/s.sh", "data/inputs.csv")
        cwd = self.repo / "tool"
        ok, why, _ = classify(["bash", "s.sh"], cwd, self.env, config=self.cfg)
        self.assertTrue(ok, why)
        self.assertIn("scope: project subtree tool", why)
        values = command_path_values(["bash", "s.sh"], cwd=cwd, home=self.home)
        self.assertTrue(any(v.endswith("data/inputs.csv") for v in values), values)
        bundle = prepare_auto_bundle(cwd, self.cfg, command=["bash", "s.sh"], home=self.home)
        try:
            self.assertIn("data/inputs.csv", bundle.files)
            self.assertIn("tool/s.sh", bundle.files)
        finally:
            bundle.cleanup()

    def test_packing_refuses_a_script_routing_would_refuse(self) -> None:
        self._repo_with({"s.sh": "lake build\nssh worker 'ls'\n"})
        with self.assertRaises(UploadGuardError) as ctx:
            bundle = prepare_auto_bundle(self.repo, self.cfg, command=["bash", "s.sh"], home=self.home)
            bundle.cleanup()
        self.assertIn("network/publishing command: ssh", str(ctx.exception))

    def test_bootstrap_markers_are_read_where_the_script_runs(self) -> None:
        _write(self.repo, "s.sh", "cd lean && lake build\ncd ../rust && cargo build\n")
        steps = detect_bootstrap_steps(self.repo, "", {"lean", "rust"}, "", script_dirs=["lean", "rust"])
        names = [s["name"] for s in steps]
        self.assertIn("elan-lean", names)
        self.assertIn("rustup-minimal", names)
        steps = detect_bootstrap_steps(self.repo, "", {"lean"}, "", script_dirs=["lean"], shell="zsh")
        self.assertEqual(steps[-1]["name"], "zsh-install")


if __name__ == "__main__":
    unittest.main()
