#!/usr/bin/env python3
"""Tests for rig-switch: switching, the hold, HTTP, the command line, the catalogue.

Covers:
  * keep_default switch mode: only start/stop, no enable/disable, job log says so
  * normal switch still disables the others and enables the target
  * busy refusal (409 "confirm") happens with and without keep_default
  * strata_stops_sd_image config flag, default off; status exposes it
  * min_hold_s: 409 "hold" refusal after a switch, config default 600, CLI --switch
    exempt, state file survives a restart ($STATE_DIRECTORY/state.json when set,
    else next to the config), an unwritable state file never fails the switch
    (warning in the job, hold kept in memory), status hold_until
  * HTTP token gate: missing/wrong token -> 401, correct -> 200/202
  * POST keep_default must be a bool; keep_default:true completes the job
  * CLI: --keep-default requires --switch; mock switch runs end to end
  * catalogue: [[models]] config parsing (bad entries warn and are skipped,
    duplicates skipped), a model added only in
    config shows up in /api/catalog and is switchable, same-GPU exclusivity,
    missing state (unit not installed -> "missing", switch refused 400),
    `vision` optional per model (default false) and reported by /api/catalog

Runs against MockSystem with temp config/token paths only. Nothing under
/opt/rig-switch, ~/.config or the real services is touched.

Run:  /usr/bin/python3.12 -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
import sys as _sys

_sys.path.insert(0, str(HERE.parent))

import rig_switch  # noqa: E402
from rig_switch import MockSystem  # noqa: E402


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-test-"))
        self._n = 0

    def controller(self, **cfg):
        # unique path per call: each controller gets its own state file, so the
        # min_hold_s window never leaks between controllers of one test
        self._n += 1
        path = self.tmp / f"cfg-{self._n}.toml"
        path.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in cfg.items()) + ("\n" if cfg else ""))
        mock = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        return rig_switch.Controller(mock, path), mock

    def test_keep_default_switch_only_starts_and_stops(self):
        ctl, mock = self.controller()
        job = ctl.switch("strata", wait=True, keep_default=True)
        self.assertEqual(job["state"], "ok", job["lines"])
        self.assertEqual(mock.calls, [("stop", "qwen"), ("reset-failed", "strata"), ("start", "strata")])
        text = "\n".join(job["lines"])
        self.assertIn("keep_default", text)
        self.assertIn("mode: keep_default", text)
        # boot defaults untouched
        self.assertEqual(mock.units["qwen"][1], "enabled")
        self.assertEqual(mock.units["strata"][1], "disabled")
        # sd-image untouched (flag default off)
        self.assertNotIn(("stop", "sd-image"), mock.calls)
        self.assertEqual(mock.units["sd-image"][0], "active")
        self.assertEqual(ctl.job.hint, "strata_reload")

    def test_normal_switch_changes_boot_defaults(self):
        ctl, mock = self.controller()
        ctl.switch("strata", wait=True)
        self.assertEqual(ctl.job.state, "ok")
        self.assertIn(("stop", "qwen"), mock.calls)
        self.assertIn(("disable", "qwen"), mock.calls)
        self.assertIn(("disable", "qwen-unc"), mock.calls)
        self.assertIn(("enable", "strata"), mock.calls)
        self.assertIn(("start", "strata"), mock.calls)
        self.assertEqual(mock.units["strata"], ["active", "enabled", mock.units["strata"][2]])
        self.assertEqual(mock.units["qwen"][1], "disabled")
        self.assertIn("mode: normal", "\n".join(ctl.job.lines))

    def test_busy_refusal_without_and_with_keep_default(self):
        ctl, mock = self.controller()
        mock.busy["qwen"] = True
        for keep_default in (False, True):
            with self.assertRaises(rig_switch.Refused) as cm:
                ctl.switch("strata", keep_default=keep_default, wait=True)
            self.assertEqual(cm.exception.code, 409)
            self.assertEqual(cm.exception.body["error"], "confirm")
            self.assertTrue(any("chat in progress" in w for w in cm.exception.body["warnings"]))
        self.assertEqual(mock.calls, [])  # refused before any systemctl call
        # force proceeds even when busy
        ctl.switch("strata", force=True, keep_default=True, wait=True)
        self.assertEqual(ctl.job.state, "ok")

    def test_second_switch_while_running_is_refused(self):
        ctl, mock = self.controller()
        mock.start_delay = 5.0  # hold the job in "running"
        ctl.switch("strata", wait=False, keep_default=True)
        try:
            with self.assertRaises(rig_switch.Refused) as cm:
                ctl.switch("unc", wait=True)  # an INACTIVE model: qwen is up already
            self.assertEqual(cm.exception.code, 409)
            self.assertEqual(cm.exception.body["error"], "job_running")
        finally:
            for _ in range(400):
                if ctl.job.state != "running":
                    break
                rig_switch.time.sleep(0.05)
        self.assertEqual(ctl.job.state, "ok")

    def test_sd_image_rule_default_off(self):
        ctl, mock = self.controller()
        self.assertFalse(ctl.stops_sd_image)
        self.assertTrue(ctl.ram_rule)  # ram_rule default unchanged
        ctl.switch("strata", wait=True)
        self.assertNotIn(("stop", "sd-image"), mock.calls)
        self.assertNotIn(("disable", "sd-image"), mock.calls)

    def test_strata_stops_sd_image_flag_on(self):
        ctl, mock = self.controller(strata_stops_sd_image=True)
        self.assertTrue(ctl.stops_sd_image)
        ctl.switch("strata", wait=True, keep_default=True)
        self.assertIn(("stop", "sd-image"), mock.calls)
        self.assertNotIn(("disable", "sd-image"), mock.calls)  # keep_default: no disable
        self.assertEqual(mock.units["sd-image"][0], "inactive")
        ctl2, mock2 = self.controller(strata_stops_sd_image=True)
        ctl2.switch("strata", wait=True)
        self.assertIn(("stop", "sd-image"), mock2.calls)
        self.assertIn(("disable", "sd-image"), mock2.calls)

    def test_status_exposes_flags(self):
        ctl, mock = self.controller(strata_stops_sd_image=True, ram_rule=False)
        st = ctl.status()
        self.assertTrue(st["strata_stops_sd_image"])
        self.assertFalse(st["ram_rule"])

    def test_switch_to_qwen_stops_strata(self):
        # start from a strata-active machine
        ctl, mock = self.controller()
        mock.units["strata"] = ["active", "enabled", 0.0]
        mock.units["qwen"] = ["inactive", "disabled", 0.0]
        ctl.switch("qwen", wait=True, keep_default=True)
        self.assertEqual(ctl.job.state, "ok")
        self.assertIn(("stop", "strata"), mock.calls)
        self.assertNotIn(("disable", "strata"), mock.calls)
        self.assertIn(("start", "qwen"), mock.calls)
        self.assertNotIn(("enable", "qwen"), mock.calls)


class HoldTests(unittest.TestCase):
    """min_hold_s: refuse /api/switch right after a successful switch."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-hold-"))
        self._n = 0
        self.token_path = self.tmp / "token"
        self.token_path.write_text("t\n")

    def controller(self, path=None, **cfg):
        self._n += 1
        if path is None:
            path = self.tmp / f"cfg-{self._n}.toml"
        path.write_text("\n".join(f"{k} = {json.dumps(v)}" for k, v in cfg.items()) + "\n")
        mock = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        return rig_switch.Controller(mock, path), mock

    def test_min_hold_default_is_600(self):
        ctl, _ = self.controller()  # empty config
        self.assertEqual(ctl.min_hold_s, 600.0)

    def test_second_switch_refused_with_hold(self):
        ctl, mock = self.controller(min_hold_s=600)
        self.assertEqual(ctl.switch("strata", wait=True, keep_default=True)["state"], "ok")
        calls_after_first = list(mock.calls)
        with self.assertRaises(rig_switch.Refused) as cm:
            ctl.switch("qwen", wait=True, keep_default=True)
        self.assertEqual(cm.exception.code, 409)
        body = cm.exception.body
        self.assertEqual(body["error"], "hold")
        self.assertEqual(body["running"], "strata")  # the last switch's target
        self.assertGreater(body["until"], rig_switch.time.time())
        self.assertLess(body["until"], rig_switch.time.time() + 601)
        self.assertEqual(mock.calls, calls_after_first)  # refused before any systemctl call
        self.assertIn("hold", body["message"])

    def test_hold_zero_disables_the_window(self):
        ctl, _ = self.controller(min_hold_s=0)
        ctl.switch("strata", wait=True, keep_default=True)
        self.assertIsNone(ctl.hold_until())
        self.assertEqual(ctl.switch("qwen", wait=True, keep_default=True)["state"], "ok")

    def test_cli_switch_is_exempt_from_hold(self):
        cfg = self.tmp / "cfg.toml"
        cfg.write_text("min_hold_s = 600\n")

        def run_cli(target):
            import contextlib
            import io
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = rig_switch.main(["--mock", "--config", str(cfg),
                                      "--token-file", str(self.token_path),
                                      "--switch", target, "--keep-default"])
            return rc, out.getvalue()

        rc, _ = run_cli("strata")
        self.assertEqual(rc, 0)
        # a second switch seconds later: not exempt would be a 2 with a hold body
        rc, out = run_cli("unc")  # an inactive model: a real switch, not a no-op
        self.assertEqual(rc, 0, out)
        self.assertNotIn("hold", out)

    def test_state_file_survives_restart(self):
        path = self.tmp / "cfg.toml"
        ctl1, _ = self.controller(path=path, min_hold_s=600)
        ctl1.switch("strata", wait=True, keep_default=True)
        state_file = ctl1.state_path
        self.assertEqual(state_file.parent, path.parent)  # next to the config
        data = json.loads(state_file.read_text())
        self.assertEqual(data["last_switch"]["target"], "strata")
        self.assertGreater(data["last_switch"]["finished"], rig_switch.time.time() - 30)

        ctl2, mock2 = self.controller(path=path, min_hold_s=600)  # "restart": same config, new Controller
        self.assertGreater(ctl2.hold_until(), rig_switch.time.time())
        with self.assertRaises(rig_switch.Refused) as cm:
            ctl2.switch("unc", wait=True, keep_default=True)
        self.assertEqual(cm.exception.body["error"], "hold")
        self.assertEqual(mock2.calls, [])

    def test_state_directory_env_overrides_path(self):
        state_dir = self.tmp / "state-dir"  # deliberately not created yet
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": str(state_dir)}):
            ctl, _ = self.controller(min_hold_s=600)
            self.assertEqual(ctl.state_path, state_dir / "state.json")
            ctl.switch("strata", wait=True, keep_default=True)
            # the directory is created on demand and the state lands there
            data = json.loads((state_dir / "state.json").read_text())
            self.assertEqual(data["last_switch"]["target"], "strata")
            self.assertGreater(data["last_switch"]["finished"], rig_switch.time.time() - 30)
            # "restart" under the same env: the hold is restored from there
            ctl2, mock2 = self.controller(min_hold_s=600)
            self.assertGreater(ctl2.hold_until(), rig_switch.time.time())
            with self.assertRaises(rig_switch.Refused) as cm:
                ctl2.switch("unc", wait=True, keep_default=True)
            self.assertEqual(cm.exception.body["error"], "hold")
            self.assertEqual(mock2.calls, [])
        # without the env var: back to the config-adjacent fallback
        ctl3, _ = self.controller(min_hold_s=600)
        self.assertEqual(ctl3.state_path,
                         ctl3.config_path.with_name(ctl3.config_path.stem + ".state.json"))
        # an empty STATE_DIRECTORY also falls back
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": "  "}):
            ctl4, _ = self.controller(min_hold_s=600)
            self.assertEqual(ctl4.state_path.parent, self.tmp)

    def test_unwritable_state_file_never_fails_the_switch(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("i am a file, not a directory")
        with mock.patch.dict(os.environ,
                             {"STATE_DIRECTORY": str(blocker) + "/state-dir"}):
            ctl, mock_sys = self.controller(min_hold_s=600)
            out = ctl.switch("strata", wait=True, keep_default=True)
            self.assertEqual(out["state"], "ok")             # the switch did not fail
            self.assertIn(("start", "strata"), mock_sys.calls)  # the work happened
            self.assertIn("warning", "\n".join(ctl.job.lines))  # job logs why
            # the hold is still in memory for this process
            self.assertGreater(ctl.hold_until(), rig_switch.time.time())
            with self.assertRaises(rig_switch.Refused) as cm:
                ctl.switch("qwen", wait=True, keep_default=True)
            self.assertEqual(cm.exception.body["error"], "hold")

    def test_status_reports_hold_until(self):
        ctl, _ = self.controller(min_hold_s=600)
        self.assertIsNone(ctl.status()["hold_until"])
        ctl.switch("strata", wait=True, keep_default=True)
        until = ctl.status()["hold_until"]
        self.assertGreater(until, rig_switch.time.time())
        self.assertLessEqual(until, rig_switch.time.time() + 601)


class HttpTests(unittest.TestCase):
    TOKEN = "sekrit-token-123"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-http-"))
        (self.tmp / "cfg.toml").write_text("")
        self.token_path = self.tmp / "token"
        self.token_path.write_text(self.TOKEN + "\n")
        self.mock = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        ctl = rig_switch.Controller(self.mock, self.tmp / "cfg.toml")
        handler = rig_switch.make_handler(ctl, rig_switch.TokenFile(self.token_path))
        self.srv = rig_switch.Server(("127.0.0.1", 0), handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.ctl = ctl

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)

    def get(self, path, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def post(self, path, body, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=json.dumps(body).encode(), method="POST")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_missing_or_wrong_token_is_401(self):
        code, body = self.get("/api/status")
        self.assertEqual(code, 401)
        self.assertEqual(self.post("/api/switch", {"to": "strata"})[0], 401)
        self.assertEqual(self.post("/api/switch", {"to": "strata"}, token="wrong-token")[0], 401)
        self.assertEqual(self.get("/api/job", token="wrong")[0], 401)

    def test_correct_token_gets_status_and_runs_job(self):
        code, body = self.get("/api/status", token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertIn("strata_stops_sd_image", body)
        code, body = self.post("/api/switch", {"to": "strata", "keep_default": True}, token=self.TOKEN)
        self.assertEqual(code, 202)
        job_id = body["job"]["id"]
        for _ in range(400):
            _, jb = self.get("/api/job", token=self.TOKEN)
            if jb["job"] and jb["job"]["id"] == job_id and jb["job"]["state"] != "running":
                break
            rig_switch.time.sleep(0.05)
        self.assertEqual(jb["job"]["state"], "ok", jb["job"]["lines"])
        self.assertIn("mode: keep_default", "\n".join(jb["job"]["lines"]))
        self.assertEqual(self.mock.calls, [("stop", "qwen"), ("reset-failed", "strata"), ("start", "strata")])

    def test_keep_default_must_be_bool(self):
        for bad in ("yes", 1, None, ["true"]):
            code, body = self.post("/api/switch", {"to": "strata", "keep_default": bad}, token=self.TOKEN)
            self.assertEqual(code, 400, bad)
            self.assertIn("keep_default", body["message"])

    def test_hold_refusal_over_http(self):
        code, body = self.get("/api/status", token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertIsNone(body["hold_until"])
        self.post("/api/switch", {"to": "strata", "keep_default": True}, token=self.TOKEN)
        for _ in range(400):  # wait for the job to finish and record the hold
            _, jb = self.get("/api/job", token=self.TOKEN)
            if jb["job"] and jb["job"]["state"] != "running":
                break
            rig_switch.time.sleep(0.05)
        self.assertEqual(jb["job"]["state"], "ok")
        code, body = self.post("/api/switch", {"to": "qwen", "keep_default": True}, token=self.TOKEN)
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "hold")
        self.assertEqual(body["running"], "strata")
        self.assertGreater(body["until"], rig_switch.time.time())
        until = None
        for _ in range(60):  # status is cached 2 s; poll until the hold shows up
            _, st = self.get("/api/status", token=self.TOKEN)
            if st.get("hold_until"):
                until = st["hold_until"]
                break
            rig_switch.time.sleep(0.05)
        self.assertIsNotNone(until)
        self.assertGreater(until, rig_switch.time.time())

    def test_busy_refusal_over_http(self):
        # refusal only applies to an ACTIVE other unit: make strata active and busy
        self.mock.units["strata"] = ["active", "enabled", 0.0]
        self.mock.busy["strata"] = True
        code, body = self.post("/api/switch", {"to": "unc"}, token=self.TOKEN)  # unc is inactive
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "confirm")
        self.assertTrue(any("chat in progress" in w for w in body["warnings"]))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-cli-"))
        self.token_path = self.tmp / "token"
        self.token_path.write_text("t\n")
        (self.tmp / "cfg.toml").write_text("")

    def run_cli(self, *args):
        return rig_switch.main(["--mock", "--config", str(self.tmp / "cfg.toml"),
                                "--token-file", str(self.tmp / "token"), *args])

    def test_keep_default_requires_switch(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            self.run_cli("--keep-default", "--status")
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("keep-default", err.getvalue())

    def test_mock_switch_keep_default_exits_zero(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.run_cli("--switch", "strata", "--keep-default")
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("mode: keep_default", text)
        self.assertIn("systemctl start strata", text)
        self.assertNotIn("disable", text)


TWO_RIGS = """
machine = "testrig"
min_hold_s = 0

[[models]]
id = "qwen"
label = "Qwen"
engine = "llama.cpp"
unit = "qwen"
port = 8090
vision = true

[[models]]
id = "strata"
label = "Strata"
engine = "strata"
unit = "strata"
port = 8094
local_port = 8096

[[models]]
id = "other-card"
label = "Model on another GPU"
engine = "llama.cpp"
unit = "other-unit"
gpu = "other"
port = 8099
"""


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-cat-"))
        self._n = 0

    def controller(self, toml=""):
        self._n += 1
        path = self.tmp / f"cfg-{self._n}.toml"
        path.write_text(toml)
        m = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        return rig_switch.Controller(m, path), m

    def test_catalogue_config_lists_models_with_state(self):
        ctl, mock = self.controller(TWO_RIGS)
        cat = ctl.catalog()
        self.assertEqual(cat["machine"], "testrig")
        self.assertEqual(cat["engines"], ["llama.cpp", "strata"])
        by_id = {m["id"]: m for m in cat["models"]}
        self.assertEqual(set(by_id), {"qwen", "strata", "other-card"})
        # qwen's unit is the mock's default-active unit; the rest are installed but idle
        self.assertEqual(by_id["qwen"]["state"], "active")
        self.assertEqual(by_id["strata"]["state"], "inactive")
        self.assertEqual(by_id["other-card"]["state"], "inactive")
        self.assertTrue(by_id["other-card"]["is_chat"])  # is_chat defaults to True
        self.assertIsNone(cat["hold_until"])
        self.assertNotIn("warnings", cat)  # nothing to warn about

    def test_catalog_reports_the_ports_and_the_start_timeout(self):
        """A gateway routes by these: "local_port" is the real HTTP port when
        an engine has a separate control port, null when it does not;
        "start_timeout" is the configured load limit, the parser default (300)
        when the entry leaves it out."""
        ctl, _ = self.controller(TWO_RIGS)
        by_id = {m["id"]: m for m in ctl.catalog()["models"]}
        self.assertEqual(by_id["strata"]["local_port"], 8096)     # as configured
        self.assertEqual(by_id["strata"]["start_timeout"], 300)   # default
        self.assertIsNone(by_id["qwen"]["local_port"])            # not configured
        self.assertEqual(by_id["qwen"]["start_timeout"], 300)
        self.assertEqual(by_id["other-card"]["port"], 8099)

    def test_vision_is_optional_and_reported(self):
        """`vision` is an optional [[models]] key: left out it is False, set it
        and /api/catalog says True. Nothing defaults a model to vision — a
        client offers an image upload only for a model that claimed it."""
        ctl, _ = self.controller("""
machine = "visionrig"
[[models]]
id = "sees"
engine = "llama.cpp"
unit = "qwen"
vision = true
[[models]]
id = "blind"
engine = "llama.cpp"
unit = "strata"
""")
        by_id = {m["id"]: m for m in ctl.catalog()["models"]}
        self.assertIs(by_id["sees"]["vision"], True)
        self.assertIs(by_id["blind"]["vision"], False)
        # ... and the two-rigs example above carries the flag through the parser
        by_id = {m["id"]: m for m in self.controller(TWO_RIGS)[0].catalog()["models"]}
        self.assertIs(by_id["qwen"]["vision"], True)
        self.assertIs(by_id["strata"]["vision"], False)

    def test_bad_entries_warn_and_duplicates_are_skipped(self):
        ctl, _ = self.controller("""
machine = "warnrig"
[[models]]
id = "good"
engine = "llama.cpp"
unit = "qwen"
[[models]]
id = "good"
engine = "llama.cpp"
unit = "qwen"
[[models]]
engine = "llama.cpp"
unit = "no-id"
[[models]]
id = "bad-engine"
engine = "tensorflow"
unit = "qwen"
[[models]]
id = "bad-unit"
engine = "llama.cpp"
unit = "not a unit name!"
[[models]]
id = "flag-unit"
engine = "llama.cpp"
unit = "--no-block"
""")
        cat = ctl.catalog()
        self.assertEqual([m["id"] for m in cat["models"]], ["good"])
        self.assertTrue(any("duplicate" in w for w in cat["warnings"]))
        self.assertTrue(any("tensorflow" in w for w in cat["warnings"]))
        self.assertTrue(any("flag-unit" in w and "valid unit" in w for w in cat["warnings"]))
        self.assertGreaterEqual(len(cat["warnings"]), 4)

    def test_unit_starting_with_a_dash_never_reaches_systemctl(self):
        # a leading "-" would be read as a systemctl flag, not a unit name
        self.assertIsNone(rig_switch._UNIT_RE.match("--no-block"))
        self.assertIsNone(rig_switch._UNIT_RE.match("-qwen"))
        self.assertIsNotNone(rig_switch._UNIT_RE.match("qwen"))
        self.assertIsNotNone(rig_switch._UNIT_RE.match("a@b.9:c-d_e"))
        ctl, mock = self.controller("""
[[models]]
id = "good"
engine = "llama.cpp"
unit = "qwen"
[[models]]
id = "flag-unit"
engine = "llama.cpp"
unit = "--no-block"
""")
        cat = ctl.catalog()
        self.assertEqual([m["id"] for m in cat["models"]], ["good"])  # flag-unit skipped
        self.assertTrue(any("flag-unit" in w and "valid unit" in w for w in cat["warnings"]))
        self.assertEqual(mock.calls, [])

    def test_broken_config_sets_config_error(self):
        ctl, _ = self.controller('machine = "oops"\n[[models\n')  # unterminated table header
        cat = ctl.catalog()
        st = ctl.status()
        for out in (cat, st):
            self.assertTrue(out.get("config_error"))
            self.assertNotIn("oops", out["config_error"])  # the parser message, not file contents
            self.assertTrue(any("config error" in w for w in out["warnings"]))
        self.assertEqual(sorted(m["id"] for m in cat["models"]),
                         ["images", "qwen", "strata", "unc"])  # the mock's demo machine

    def test_the_mock_without_models_is_the_demo_machine(self):
        ctl, mock = self.controller("")  # no [[models]] at all
        cat = ctl.catalog()
        self.assertEqual(sorted(m["id"] for m in cat["models"]),
                         ["images", "qwen", "strata", "unc"])
        job = ctl.switch("strata", wait=True, keep_default=True)
        self.assertEqual(job["state"], "ok", job["lines"])
        self.assertEqual(mock.calls, [("stop", "qwen"), ("reset-failed", "strata"), ("start", "strata")])
        self.assertEqual(ctl.job.hint, "strata_reload")

    def test_model_added_in_config_is_switchable_and_exclusive(self):
        ctl, mock = self.controller(TWO_RIGS)
        cat = ctl.catalog()
        self.assertIn("other-card", {m["id"] for m in cat["models"]})
        # switching to strata stops the running same-GPU chat model first
        job = ctl.switch("strata", wait=True, keep_default=True)
        self.assertEqual(job["state"], "ok", job["lines"])
        self.assertEqual(mock.calls, [("stop", "qwen"), ("reset-failed", "strata"), ("start", "strata")])
        # switching to the model on another GPU stops no chat model
        mock.calls.clear()
        job = ctl.switch("other-card", wait=True, keep_default=True, force=True)
        self.assertEqual(job["state"], "ok", job["lines"])
        self.assertEqual(mock.calls, [("reset-failed", "other-unit"), ("start", "other-unit")])

    def test_missing_unit_is_missing_and_non_switchable(self):
        ctl, mock = self.controller(TWO_RIGS)
        mock.not_installed.add("other-unit")
        cat = ctl.catalog()
        states = {m["id"]: m["state"] for m in cat["models"]}
        self.assertEqual(states["other-card"], "missing")
        self.assertEqual(states["qwen"], "active")
        with self.assertRaises(rig_switch.Refused) as cm:
            ctl.switch("other-card", wait=True)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual(cm.exception.body["error"], "not_installed")
        self.assertEqual(mock.calls, [])  # refused before any systemctl call
        # the rest of the catalogue still switches
        job = ctl.switch("strata", wait=True, keep_default=True)
        self.assertEqual(job["state"], "ok", job["lines"])

    def test_unknown_target_is_a_400(self):
        ctl, _ = self.controller(TWO_RIGS)
        with self.assertRaises(rig_switch.Refused) as cm:
            ctl.switch("no-such-model", wait=True)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual(cm.exception.body["error"], "bad_request")

    def test_the_example_config_parses(self):
        cfg = rig_switch.load_config(HERE.parent / "examples" / "two-cards.toml")
        self.assertEqual(cfg["config_warnings"], [])        # every entry loads, none skipped
        by_id = {m["id"]: m for m in cfg["models"]}
        self.assertEqual(set(by_id), {"qwen", "strata", "images"})
        self.assertEqual(by_id["qwen"]["gpu"], by_id["strata"]["gpu"])
        self.assertNotEqual(by_id["images"]["gpu"], by_id["qwen"]["gpu"])
        self.assertFalse(by_id["images"]["is_chat"])
        self.assertTrue(set(m["gpu"] for m in cfg["models"]) <= set(cfg["gpus"]))

    def test_a_failed_switch_shows_the_models_log_file(self):
        ctl, mock = self.controller(TWO_RIGS.replace("local_port = 8096",
                                                     'local_port = 8096\nlog_file = "~/engine.log"'))
        mock.fail.add("strata")
        job = ctl.switch("strata", wait=True)
        self.assertEqual(job["state"], "failed")
        self.assertIn(f"--- tail {Path.home() / 'engine.log'} ---", job["logs"])


class CatalogHttpTests(unittest.TestCase):
    TOKEN = "cat-token-123"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-cath-"))
        (self.tmp / "cfg.toml").write_text(TWO_RIGS)
        self.token_path = self.tmp / "token"
        self.token_path.write_text(self.TOKEN + "\n")
        self.mock = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        ctl = rig_switch.Controller(self.mock, self.tmp / "cfg.toml")
        handler = rig_switch.make_handler(ctl, rig_switch.TokenFile(self.token_path))
        self.srv = rig_switch.Server(("127.0.0.1", 0), handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)

    def get(self, path, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_catalog_endpoint(self):
        self.assertEqual(self.get("/api/catalog")[0], 401)
        code, cat = self.get("/api/catalog", token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(cat["machine"], "testrig")
        self.assertEqual(cat["engines"], ["llama.cpp", "strata"])
        self.assertIsNone(cat["hold_until"])
        by_id = {m["id"]: m for m in cat["models"]}
        self.assertEqual(set(by_id), {"qwen", "strata", "other-card"})
        self.assertEqual(by_id["qwen"]["state"], "active")
        self.assertEqual(by_id["strata"]["state"], "inactive")
        # the vision flag reaches the client over HTTP, per model
        self.assertIs(by_id["qwen"]["vision"], True)
        self.assertIs(by_id["strata"]["vision"], False)
        self.assertIs(by_id["other-card"]["vision"], False)
        # a model that is not installed shows up as missing
        self.mock.not_installed.add("strata")
        code, cat = self.get("/api/catalog", token=self.TOKEN)
        self.assertEqual(code, 200)
        by_id = {m["id"]: m for m in cat["models"]}
        self.assertEqual(by_id["strata"]["state"], "missing")

    def test_broken_config_gives_config_error_in_both_endpoints(self):
        (self.tmp / "broken.toml").write_text('machine = "oops"\n[[models\n')
        ctl = rig_switch.Controller(self.mock, self.tmp / "broken.toml")
        handler = rig_switch.make_handler(ctl, rig_switch.TokenFile(self.token_path))
        srv = rig_switch.Server(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)

        def get(path):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}")
            req.add_header("Authorization", f"Bearer {self.TOKEN}")
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())

        code, st = self.get("/api/status", token=self.TOKEN)  # the healthy config: no error
        self.assertEqual(code, 200)
        self.assertIsNone(st["config_error"])
        code, st = get("/api/status")
        self.assertEqual(code, 200)
        self.assertTrue(st["config_error"])
        self.assertTrue(any("config error" in w for w in st["warnings"]))
        code, cat = get("/api/catalog")
        self.assertEqual(code, 200)
        self.assertEqual(cat["config_error"], st["config_error"])
        self.assertTrue(any("config error" in w for w in cat["warnings"]))
        self.assertEqual(sorted(m["id"] for m in cat["models"]),
                         ["images", "qwen", "strata", "unc"])


if __name__ == "__main__":
    unittest.main(verbosity=2)