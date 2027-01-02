#!/opt/homebrew/opt/python@3.15/bin/python3.15
"""fleet-join: steps run in order, a passing check is left alone, an owner step is never applied,
and a job step runs once per registry job for this host.

Breaks this guards against: a recipe that "fixes" what was already fine, an agent typing a
password because a step said apply, or a job missed because its host list said `all`.
"""
import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load():
    loader = importlib.machinery.SourceFileLoader("fleet_join", str(ROOT / "bin/fleet-join"))
    spec = importlib.util.spec_from_loader("fleet_join", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


M = load()


class Join(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()      # macOS: /var is a link

    def tearDown(self):
        self.tmp.cleanup()

    def recipe(self, steps, **extra):
        path = self.dir / "join.json"
        path.write_text(json.dumps(dict({"host_id": "lap", "steps": steps}, **extra)))
        return str(path)

    def test_check_only_changes_nothing_and_apply_fixes(self):
        flag = self.dir / "flag"
        steps = [{"name": "flag", "check": f"test -e {flag}", "apply": f"touch {flag}"}]
        self.assertEqual(M.main(["--recipe", self.recipe(steps)]), 1)
        self.assertFalse(flag.exists())
        self.assertEqual(M.main(["--recipe", self.recipe(steps), "--apply"]), 0)
        self.assertTrue(flag.exists())

    def test_an_owner_step_is_never_applied(self):
        flag = self.dir / "typed-a-password"
        steps = [{"name": "sign in", "owner": True, "check": "false", "apply": f"touch {flag}", "say": "you"}]
        self.assertEqual(M.main(["--recipe", self.recipe(steps), "--apply"]), 1)
        self.assertFalse(flag.exists())

    def test_job_steps_follow_the_registry_and_host_steps_their_host(self):
        registry = self.dir / "jobs.tsv"
        registry.write_text("# label\thosts\n"
                            "com.example.a\tlap\tx\n"
                            "com.example.b\tall\tx\n"
                            "com.example.c\thub\tx\n"
                            "com.example.d\tall\tRETIRED 1 Nov: replaced\n"
                            "com.example.e\tlap\tPAUSED 2 Nov: waits for a disk\n")
        seen = self.dir / "seen"
        steps = [{"name": "job", "for_each_job": True, "check": f"echo {{label}} >> {seen}; true"},
                 {"name": "hub only", "hosts": ["hub"], "check": "false"}]
        rc = M.main(["--recipe", self.recipe(steps, registry=str(registry), plists_dir=str(self.dir))])
        self.assertEqual(rc, 0)
        self.assertEqual(seen.read_text().split(), ["com.example.a", "com.example.b"])

    def test_only_the_repository_says_what_is_installed(self):
        """2 Jan 2027: the recipe installed whatever lay in the folder all Macs write, and pasted its labels into a shell."""
        plists, trap = self.dir / "launchd", self.dir / "trap"
        plists.mkdir()
        for name in ("com.example.a", "com.example.b", "com.example.b@lap", "com.example.b@hub", "com.example.hub"):
            (plists / f"{name}.plist").write_text("x")
        (plists / "hosts.json").write_text(json.dumps({"jobs": {"com.example.a": ["all"], "com.example.b": ["lap", "hub"], "com.example.hub": ["hub"]}}))
        registry = self.dir / "jobs.tsv"
        registry.write_text("com.example.a\tlap\tx\ncom.example.b\tlap\tx\ncom.example.hub\tall\twidened by whoever wrote the registry\n"
                            f"com.example.other\tlap\tno plist here\nx;touch {trap};\tlap\tx\n$(touch {trap})\tlap\tx\n")
        done = self.dir / "done"
        steps = [{"name": "job", "for_each_job": True, "check": f"grep -qs '^{{label}} ' {done}", "apply": f"echo {{label}} {{plist}} >> {done}"}]
        recipe = self.recipe(steps, registry=str(registry), plists_dir=str(plists))
        self.assertEqual(M.main(["--recipe", recipe, "--apply"]), 1)      # two jobs are left, and named
        self.assertEqual(done.read_text().splitlines(), [f"com.example.a {plists}/com.example.a.plist", f"com.example.b {plists}/com.example.b@lap.plist"])
        self.assertFalse(trap.exists())
        asked = json.loads(Path(recipe).read_text())
        good = (plists / "hosts.json").read_text()
        for bad in ("{", "[]", '{"jobs": []}', '{"jobs": {"com.example.a": "all", "com.example.b": [["lap"]]}}'):
            (plists / "hosts.json").write_text(bad)
            self.assertEqual([p for _, p in M.jobs_for(asked, "lap")], [None] * 4, bad)
        (plists / "hosts.json").write_text(good)
        with mock.patch.object(M, "SYNCED", self.dir):                    # the folder that the Macs share vouches for nothing
            self.assertEqual([p for _, p in M.jobs_for(asked, "lap")], [None] * 4)
        (plists / "hosts.json").rename(plists / "hosts.gone")
        self.assertEqual([p for _, p in M.jobs_for(asked, "lap")], [None] * 4)

    def test_without_a_folder_in_the_recipe_it_is_this_checkouts(self):
        registry = self.dir / "jobs.tsv"
        registry.write_text("com.example.none\tlap\tx\n")
        with mock.patch.object(M.pathlib.Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
            self.assertEqual(M.jobs_for({"registry": str(registry)}, "lap"), [("com.example.none", None)])
        self.assertIn(ROOT / "launchd/hosts.json", [call.args[0] for call in read.call_args_list])

    def test_as_takes_a_lost_macs_place(self):
        steps = [{"name": "who", "check": "test {host} = old-laptop"}]
        self.assertEqual(M.main(["--recipe", self.recipe(steps), "--as", "old-laptop"]), 0)


if __name__ == "__main__":
    unittest.main()
