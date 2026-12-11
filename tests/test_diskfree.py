#!/opt/homebrew/opt/python@3.15/bin/python3.15
"""fleet/diskfree.py: the two free-space figures, and what happens when the helper cannot give the second.

The real helper is bin/avail-important (Swift). These tests stand a shell script in for it, in the place the
module looks, so nothing here needs Xcode; the stand-in prints whatever the test wrote in `answer` beside it.
`df`'s figure is fixed at 17 GB, so the tests read the same on an empty disk and a full one.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fleet import diskfree  # noqa: E402

GB = 1_000_000_000
PLAIN = 17 * GB
IMPORTANT = 68 * GB


class DiskFree(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.answer = self.home / "answer"
        helper = self.home / "avail-important"
        helper.write_text('#!/bin/sh\ncat "$(dirname "$0")/answer"\n')
        helper.chmod(0o755)
        patcher = patch.object(diskfree, "HELPER", helper)
        patcher.start()
        self.addCleanup(patcher.stop)

    def df_says_17_gb(self):
        """`df` reports 17 GB free on this volume, whatever the Mac the tests run on has."""
        return patch.object(diskfree, "plain_free_bytes", return_value=PLAIN)

    def test_a_larger_answer_is_the_important_figure_and_the_plain_one_stays(self):
        self.answer.write_text(f"{IMPORTANT}\n")
        with self.df_says_17_gb():
            self.assertEqual(diskfree.free_bytes(self.home), (PLAIN, IMPORTANT))

    def test_an_answer_below_df_is_not_believed(self):
        # A larger figure may only relax a check. A smaller one would tighten it, so it is dropped.
        self.answer.write_text("1000\n")
        with self.df_says_17_gb():
            self.assertEqual(diskfree.free_bytes(self.home), (PLAIN, PLAIN))

    def test_no_helper_means_both_figures_are_df_and_nothing_is_run(self):
        with self.df_says_17_gb(), patch.object(diskfree, "HELPER", self.home / "not-built"), \
             patch.object(diskfree.subprocess, "run") as run:
            self.assertEqual(diskfree.free_bytes(self.home), (PLAIN, PLAIN))
        run.assert_not_called()

    def test_a_failing_garbage_or_empty_answer_keeps_df(self):
        for text, code in (("", 1), ("not a number\n", 0), ("-5\n", 0), ("", 0)):
            def run(argv, **kw):
                self.assertEqual(argv, [str(diskfree.HELPER), str(self.home)])
                self.assertEqual(kw["timeout"], 5)
                return SimpleNamespace(returncode=code, stdout=text, stderr="")
            with self.df_says_17_gb(), patch.object(diskfree, "_helper_ready", return_value=True):
                self.assertEqual(diskfree.free_bytes(self.home, run=run), (PLAIN, PLAIN), text)

    def test_a_timed_out_or_unrunnable_helper_keeps_df(self):
        for error in (subprocess.TimeoutExpired("avail-important", 5), OSError("cannot run")):
            def run(argv, **kw):
                raise error
            with self.df_says_17_gb(), patch.object(diskfree, "_helper_ready", return_value=True):
                self.assertEqual(diskfree.free_bytes(self.home, run=run), (PLAIN, PLAIN))

    def test_nothing_is_cached(self):
        for answer in (IMPORTANT, IMPORTANT + 2 * GB):
            self.answer.write_text(f"{answer}\n")
            with self.df_says_17_gb():
                self.assertEqual(diskfree.free_bytes(self.home), (PLAIN, answer))

    def test_only_the_last_line_of_the_answer_counts(self):
        self.answer.write_text(f"warning from the helper\n{IMPORTANT}\n")
        with self.df_says_17_gb():
            self.assertEqual(diskfree.free_bytes(self.home)[1], IMPORTANT)

    def test_each_call_runs_the_helper_again(self):
        self.answer.write_text(f"{IMPORTANT}\n")
        seen = []
        real = subprocess.run
        def run(argv, **kw):
            seen.append(argv)
            return real(argv, **kw)
        with self.df_says_17_gb():
            diskfree.free_bytes(self.home, run=run)
            self.answer.write_text(f"{IMPORTANT + 2 * GB}\n")
            self.assertEqual(diskfree.free_bytes(self.home, run=run), (PLAIN, IMPORTANT + 2 * GB))
        self.assertEqual(len(seen), 2)

    def test_an_unreadable_path_raises_as_statvfs_does(self):
        self.answer.write_text(f"{IMPORTANT}\n")
        with self.assertRaises(OSError):
            diskfree.free_bytes(self.home / "no-such-folder")


if __name__ == "__main__":
    unittest.main()
