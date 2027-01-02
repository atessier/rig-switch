#!/usr/bin/env python3
"""The same models are restricted as before the setting got that name, and no config with the older name is used.

OLD is the word that was used, put together here so that it is nowhere in the tree.

Run:  /usr/bin/python3.12 -m unittest discover -s tests
"""
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rig_switch  # noqa: E402

OLD = "un" + "censored"


def machine(path):
    return rig_switch.Controller(rig_switch.MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001), Path(path))


class Flags(unittest.TestCase):
    # What the code before the rename (061c0e6) said of each config: the id now, restricted.
    # test_private_rigs.py runs this again with those of two real rigs, which are not published.
    CONFIGS = {"examples/two-cards.toml": [("qwen", False), ("strata", False), ("images", False)]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "c.toml"

    def main(self, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(rig_switch, "Server", side_effect=AssertionError("it listens")):
            return rig_switch.main(["--mock", "--config", str(self.path), *args]), err.getvalue()

    def test_the_same_models_are_restricted(self):
        for name, rows in self.CONFIGS.items():
            with self.subTest(name):
                ctl = machine(ROOT / name)
                self.assertEqual([(m["id"], m["restricted"]) for m in ctl.catalog()["models"]], rows)
                self.assertEqual({k: i["restricted"] for k, i in ctl.status()["items"].items()}, dict(rows))

    def test_the_configs_here_have_no_unknown_setting(self):
        for name in self.CONFIGS:
            self.assertEqual(rig_switch.load_config(ROOT / name)["unknown_settings"], [], name)

    def test_it_does_not_start_with_an_old_name(self):
        model = '[[models]]\nid = "a"\nunit = "a"\n'
        for name in (OLD, f"allow_{OLD}"):
            for text, said in ((f"{model}{name} = true\n", f"unknown setting: {name} (in [[models]] a)"),
                               (f"{model}{name} = false\n", f"unknown setting: {name} (in [[models]] a)"),
                               (f"{name} = true\n{model}", f"unknown setting: {name}.")):
                self.path.write_text(text)
                for args in ((), ("--status",), ("--switch", "a")):
                    code, err = self.main(*args)
                    self.assertEqual(code, 2)
                    self.assertIn(said, err)

    def test_every_config_with_the_old_name_is_refused(self):
        for name, rows in self.CONFIGS.items():
            if any(flag for _, flag in rows):
                self.path.write_text((ROOT / name).read_text().replace("restricted =", f"{OLD} ="))
                code, err = self.main()
                self.assertEqual(code, 2)
                self.assertEqual(err.count(f"{OLD} (in [[models]]"), sum(flag for _, flag in rows))

    def test_a_misplaced_setting_of_the_machine_is_a_warning_but_not_this_one(self):
        self.path.write_text('[[models]]\nid = "a"\nunit = "a"\nbind = "127.0.0.1"\n')
        cfg = rig_switch.load_config(self.path)
        self.assertEqual((cfg["unknown_settings"], cfg["models"][0]["restricted"]), ([], False))
        self.assertEqual(cfg["config_warnings"], ["ignored: bind (in [[models]] a) belongs above the first table"])
        self.path.write_text('restricted = true\n[[models]]\nid = "a"\nunit = "a"\n')
        self.assertEqual(self.main()[0], 2)

    def test_with_the_new_name_it_starts(self):
        self.path.write_text('[[models]]\nid = "a"\nunit = "a"\nrestricted = true\n')
        with self.assertRaisesRegex(AssertionError, "it listens"):
            self.main()

    def test_an_old_name_that_appears_while_it_runs_opens_nothing(self):
        text = '[[models]]\nid = "a"\nunit = "a"\n{} = true\n[[models]]\nid = "b"\nunit = "b"\n'
        self.path.write_text(text.format("restricted"))
        ctl = machine(self.path)
        for name in ("restricted", OLD):
            self.path.write_text(text.format(name))
            cat = ctl.catalog()
            self.assertEqual({m["id"]: m["restricted"] for m in cat["models"]}, {"a": True, "b": False})
        self.assertIn(f"unknown setting: {OLD} (in [[models]] a)", cat["warnings"])


class TheMock(unittest.TestCase):
    def test_its_name_and_labels(self):
        with mock.patch.object(rig_switch.socket, "gethostname", return_value="a-private-name"):
            cat = machine("/nonexistent/c.toml").catalog()
            self.assertEqual(cat["machine"], "main-rig")
            real = rig_switch.load_config(Path("/nonexistent/c.toml"))
        self.assertEqual(real["machine"], "a-private-name")         # a real one is named as before
        self.assertEqual([(m["id"], m["label"], m["restricted"]) for m in cat["models"]],
                         [("qwen", "Chat model A", False), ("strata", "Chat model B", False),
                          ("unc", "Chat model C restricted", True), ("images", "Image server", False)])

    def test_a_config_can_name_it(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "c.toml").write_text('machine = "rig2"\n')
            self.assertEqual(machine(Path(d) / "c.toml").catalog()["machine"], "rig2")


class TheWord(unittest.TestCase):
    WORD = "un" + "censor"

    def hits(self, root):
        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        found = git("grep", "-i", "-n", self.WORD)
        self.assertIn(found.returncode, (0, 1), found.stderr)       # 1: nothing found
        return found.stdout.splitlines() + [f for f in git("ls-files").stdout.splitlines() if self.WORD in f.lower()]

    @unittest.skipUnless((ROOT / ".git").exists(), "not a git checkout")
    def test_it_is_in_no_tracked_file(self):
        self.assertEqual(self.hits(ROOT), [])

    def test_it_would_be_found(self):
        for name, text in (("a.toml", f"{OLD} = true\n"), ("b.md", f"{OLD.upper()}\n"), (f"{OLD}.txt", "x\n")):
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / name).write_text(text)
                subprocess.run(["git", "-C", d, "init", "-q"], check=True)
                subprocess.run(["git", "-C", d, "add", "."], check=True)
                self.assertEqual(len(self.hits(d)), 1)


if __name__ == "__main__":
    unittest.main()
