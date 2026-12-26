#!/usr/bin/env python3
"""What a second machine needs from the config: bind, [gpus], boot_default_changes,
allowed_origins, family, and a switch to a model that is already up.

MockSystem and temp configs only; no port is opened outside 127.0.0.1.

Run:  /usr/bin/python3.12 -m unittest discover -s tests
"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock as _mock

import rig_switch
from rig_switch import MockSystem

class RecordingMock(MockSystem):
    """MockSystem that remembers which bus /api/status asked about."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.buses: list[str] = []

    def gpu(self, bus):
        self.buses.append(bus)
        return super().gpu(bus)


SECOND = """
machine = "testrig"
bind = "0.0.0.0"
boot_default_changes = false
min_hold_s = 600

[gpus]
all = "00000000:65:00.0"

[[models]]
id = "llama-qwen4"
label = "Qwen4-35B stock"
engine = "llama.cpp"
unit = "llama-qwen4"
gpu = "all"
port = 8080

[[models]]
id = "llama-uncensored"
label = "Qwen4 uncensored v6"
engine = "llama.cpp"
unit = "llama-uncensored"
gpu = "all"
port = 8080
uncensored = true
family = "qwen4-unc-v6"
"""


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-tex-"))
        self.n = 0

    def cfg(self, text):
        self.n += 1
        p = self.tmp / f"cfg-{self.n}.toml"
        p.write_text(text)
        return rig_switch.load_config(p)

    def test_bind_defaults_to_loopback(self):
        self.assertEqual(self.cfg("")["bind"], "127.0.0.1")
        self.assertEqual(self.cfg('bind = "0.0.0.0"\nmachine = "x"\n')["bind"], "0.0.0.0")

    def test_bad_bind_falls_back_with_a_warning(self):
        cfg = self.cfg("bind = 8093\n")
        self.assertEqual(cfg["bind"], "127.0.0.1")
        self.assertTrue(any("bind" in w for w in cfg["config_warnings"]))

    def test_there_are_no_built_in_cards_or_models(self):
        cfg = self.cfg("")
        self.assertEqual((cfg["gpus"], cfg["models"]), ({}, []))
        self.assertEqual(self.cfg('[gpus]\nall = "00000000:65:00.0"\n')["gpus"],
                         {"all": "00000000:65:00.0"})

    def test_bad_gpu_entries_are_dropped_not_fatal(self):
        cfg = self.cfg('[gpus]\nall = "00000000:65:00.0"\nbad = 5\nempty = ""\n')
        self.assertEqual(cfg["gpus"], {"all": "00000000:65:00.0"})
        self.assertTrue(any("bad" in w for w in cfg["config_warnings"]))
        self.assertEqual(self.cfg("gpus = 5\n")["gpus"], {})

    def test_a_model_without_gpu_is_on_the_first_card(self):
        model = '[[models]]\nid = "a"\nunit = "a"\n'
        self.assertEqual(self.cfg('[gpus]\nbig = "1"\nsmall = "2"\n' + model)["models"][0]["gpu"], "big")
        self.assertEqual(self.cfg(model)["models"][0]["gpu"], rig_switch.DEFAULT_GPU)

    def test_allowed_origins(self):
        local = set(rig_switch.LOCAL_ORIGINS)
        self.assertEqual(self.cfg("")["allowed_origins"], local)
        cfg = self.cfg('allowed_origins = ["http://192.0.2.10:8098/", "https://Rig.example"]\n')
        self.assertEqual(cfg["allowed_origins"], local | {"http://192.0.2.10:8098", "https://rig.example"})
        self.assertEqual(cfg["config_warnings"], [])
        for bad in ('"*"', '["*"]', '[5]', '["null"]', '["192.0.2.10"]', '["http://a/b"]'):
            cfg = self.cfg(f"allowed_origins = {bad}\n")
            self.assertEqual(cfg["allowed_origins"], local, bad)
            self.assertTrue(any("allowed_origins" in w for w in cfg["config_warnings"]), bad)

    def test_boot_default_changes_defaults_to_true(self):
        self.assertTrue(self.cfg("")["boot_default_changes"])
        self.assertFalse(self.cfg("boot_default_changes = false\n")["boot_default_changes"])
        cfg = self.cfg("boot_default_changes = \"no\"\n")  # not a bool
        self.assertTrue(cfg["boot_default_changes"])
        self.assertTrue(any("boot_default_changes" in w for w in cfg["config_warnings"]))

    def test_family_is_optional(self):
        cfg = self.cfg(SECOND)
        by_id = {m["id"]: m for m in cfg["models"]}
        self.assertEqual(by_id["llama-uncensored"]["family"], "qwen4-unc-v6")
        self.assertIsNone(by_id["llama-qwen4"]["family"])


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-tex-"))
        self.n = 0

    def controller(self, text, **kw):
        self.n += 1
        p = self.tmp / f"cfg-{self.n}.toml"
        p.write_text(text)
        sysm = RecordingMock(echo=lambda s: None, start_delay=0.0, tick=0.001, **kw)
        return rig_switch.Controller(sysm, p), sysm

    def test_status_probes_the_configured_cards(self):
        ctl, sysm = self.controller(SECOND)
        st = ctl.status()
        self.assertEqual(sysm.buses, ["00000000:65:00.0"])  # the machine's own bus
        self.assertEqual(list(st["gpus"]), ["all"])
        self.assertNotIn("4060", st["gpus"])
        self.assertEqual(st["main_gpu"], "all")
        self.assertEqual(st["boot_default_changes"], False)
        self.assertEqual(st["machine"], "testrig")

    def test_status_without_gpus_reads_no_card(self):
        ctl, sysm = self.controller('[[models]]\nid = "a"\nunit = "a"\ngpu = "big"\n')
        st = ctl.status()
        self.assertEqual((sysm.buses, st["gpus"], st["main_gpu"]), ([], {}, "big"))
        self.assertTrue(st["boot_default_changes"])

    def test_on_main_and_its_old_name(self):
        ctl, sysm = self.controller(SECOND)
        self.assertEqual(ctl.status()["on_main"], "none")
        ctl.switch("llama-qwen4", wait=True)
        st = ctl.status()
        self.assertEqual((st["on_main"], st["on_4060"]), ("llama-qwen4", "llama-qwen4"))

    def test_two_on_a_card_that_is_not_in_gpus_are_reported(self):
        ctl, sysm = self.controller("".join(f'[[models]]\nid = "{m}"\nunit = "{m}"\ngpu = "x"\n' for m in "ab"))
        for m in "ab":
            sysm.units[m] = ["active", "disabled", 0.0]
        self.assertTrue(any("both up on the x" in w for w in ctl.status()["warnings"]))

    def test_the_real_system_has_no_demo_machine(self):
        for path in (self.tmp / "none.toml", self.tmp / "empty.toml"):
            if path.stem == "empty":
                path.write_text("")
            ctl = rig_switch.Controller(rig_switch.System(dry_run=True), path)
            cat = ctl.catalog()
            self.assertEqual(cat["models"], [])
            self.assertTrue(any("nothing to switch" in w for w in cat["warnings"]))
            with self.assertRaises(rig_switch.Refused):
                ctl.switch("qwen", wait=True)

    def test_catalog_reports_family_boot_mode_and_gpus(self):
        ctl, _ = self.controller(SECOND)
        cat = ctl.catalog()
        self.assertFalse(cat["boot_default_changes"])
        self.assertEqual(cat["gpus"], {"all": "00000000:65:00.0"})
        by_id = {m["id"]: m for m in cat["models"]}
        self.assertEqual(by_id["llama-uncensored"]["family"], "qwen4-unc-v6")
        self.assertIsNone(by_id["llama-qwen4"]["family"])
        self.assertTrue(by_id["llama-uncensored"]["uncensored"])


class BootModeTests(unittest.TestCase):
    """boot_default_changes = false: no enable/disable, ever."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-tex-"))
        self.n = 0

    def controller(self, text=""):
        self.n += 1
        p = self.tmp / f"cfg-{self.n}.toml"
        p.write_text(text or SECOND)
        return rig_switch.Controller(MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001), p)

    def test_switch_never_enables_or_disables(self):
        ctl = self.controller()
        for to in ("llama-qwen4", "llama-uncensored", "llama-qwen4"):
            job = ctl.switch(to, wait=True, keep_default=False, hold_exempt=True)
            self.assertEqual(job["state"], "ok", job["lines"])
        calls = [a for a, _ in ctl.sys.calls]
        self.assertNotIn("enable", calls)
        self.assertNotIn("disable", calls)
        self.assertIn("start", calls)
        self.assertIn("stop", calls)

    def test_keep_default_is_reported_in_the_job(self):
        ctl = self.controller()
        job = ctl.switch("llama-uncensored", wait=True)
        text = "\n".join(job["lines"])
        self.assertIn("mode: keep_default", text)
        self.assertNotIn("mode: normal", text)

    def test_normal_mode_still_changes_boot_defaults(self):
        ctl = self.controller(SECOND.replace("boot_default_changes = false",
                                               "boot_default_changes = true"))
        ctl.switch("llama-uncensored", wait=True)
        calls = [a for a, _ in ctl.sys.calls]
        self.assertIn("enable", calls)
        self.assertIn("disable", calls)

    def test_boot_default_changes_false_stops_others_on_the_same_card(self):
        ctl = self.controller()
        ctl.switch("llama-qwen4", wait=True, hold_exempt=True)
        self.assertEqual(ctl.sys.unit_state("llama-qwen4")[0], "active")
        ctl.switch("llama-uncensored", wait=True, hold_exempt=True)
        self.assertEqual(ctl.sys.unit_state("llama-uncensored")[0], "active")
        self.assertEqual(ctl.sys.unit_state("llama-qwen4")[0], "inactive")  # mutually exclusive
        self.assertNotIn("enable", [a for a, _ in ctl.sys.calls])


class AlreadyUpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-tex-"))
        self.n = 0
        self.token_path = self.tmp / "token"
        self.token_path.write_text("tok-123\n")

    def controller(self, text=""):
        self.n += 1
        p = self.tmp / f"cfg-{self.n}.toml"
        p.write_text(text or SECOND)
        sysm = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        return rig_switch.Controller(sysm, p), sysm

    def test_running_and_healthy_is_already_running_without_a_job(self):
        ctl, sysm = self.controller()
        sysm.units["llama-qwen4"] = ["active", "disabled", 0.0]  # up since before
        res = ctl.switch("llama-qwen4", wait=True)
        self.assertEqual(res["state"], "already_running")
        self.assertEqual(res["model"], "llama-qwen4")
        self.assertIsNone(ctl.job)                  # no job was created
        self.assertEqual(sysm.calls, [])            # nothing was switched
        self.assertIsNone(ctl.hold_until())         # and no hold was recorded

    def test_active_but_not_answering_yet_is_starting(self):
        ctl, sysm = self.controller()
        sysm.start_delay = 999.0                    # the engine is still loading
        sysm.units["llama-uncensored"] = ["active", "disabled", rig_switch.time.monotonic()]
        res = ctl.switch("llama-uncensored", wait=True)
        self.assertEqual(res["state"], "starting")
        self.assertEqual(sysm.calls, [])
        self.assertIsNone(ctl.job)

    def test_a_model_that_is_down_still_switches(self):
        ctl, sysm = self.controller()
        res = ctl.switch("llama-qwen4", wait=True)
        self.assertEqual(res["state"], "ok")
        self.assertIn(("start", "llama-qwen4"), sysm.calls)

    def test_switching_to_a_running_model_is_not_held(self):
        # the hold is about not churning the card; asking for what is already up
        # is a no-op, so min_hold_s must not turn it into a 409
        ctl, sysm = self.controller()
        ctl.switch("llama-qwen4", wait=True)                 # records a hold
        self.assertIsNotNone(ctl.hold_until())
        sysm.units["llama-qwen4"] = ["active", "disabled", 0.0]
        res = ctl.switch("llama-qwen4", wait=True)
        self.assertEqual(res["state"], "already_running")
        self.assertEqual(sysm.calls, [("reset-failed", "llama-qwen4"), ("start", "llama-qwen4")])

    def test_a_job_in_flight_is_refused_before_any_noop(self):
        # the card is mid-change: "already running" would be a lie
        ctl, sysm = self.controller()
        sysm.start_delay = 30.0                     # keep the job "running"
        job = ctl.switch("llama-qwen4", wait=False)
        self.assertEqual(job["state"], "running")
        try:
            with self.assertRaises(rig_switch.Refused) as cm:
                ctl.switch("llama-qwen4", wait=True)   # the very model being started
            self.assertEqual(cm.exception.code, 409)
            self.assertEqual(cm.exception.body["error"], "job_running")
        finally:
            sysm.start_delay = 0.0
            for _ in range(200):
                if ctl.job.state != "running":
                    break
                rig_switch.time.sleep(0.05)
        self.assertEqual(ctl.job.state, "ok")


class HttpAlreadyUpTests(unittest.TestCase):
    TOKEN = "tok-http-123"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-tex-"))
        cfg = self.tmp / "cfg.toml"
        cfg.write_text(SECOND)
        self.token_path = self.tmp / "token"
        self.token_path.write_text(self.TOKEN + "\n")
        self.mock = MockSystem(echo=lambda s: None, start_delay=0.0, tick=0.001)
        self.ctl = rig_switch.Controller(self.mock, cfg)
        self.handler = rig_switch.make_handler(self.ctl, rig_switch.TokenFile(self.token_path))
        self.srv = rig_switch.Server(("127.0.0.1", 0), self.handler)
        self.port = self.srv.server_address[1]
        import threading
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=5)

    def _req(self, method, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_already_running_answers_200_with_a_state(self):
        self.mock.units["llama-qwen4"] = ["active", "disabled", 0.0]
        code, body = self._req("POST", "/api/switch", {"to": "llama-qwen4"}, token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(body["state"], "already_running")
        self.assertNotIn("job", body)
        self.assertEqual(self.mock.calls, [])

    def test_starting_answers_200_with_a_state(self):
        self.mock.start_delay = 999.0
        self.mock.units["llama-uncensored"] = ["active", "disabled", rig_switch.time.monotonic()]
        code, body = self._req("POST", "/api/switch", {"to": "llama-uncensored"}, token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(body["state"], "starting")

    def test_noop_body_has_no_internal_kind_field(self):
        self.mock.units["llama-qwen4"] = ["active", "disabled", rig_switch.time.monotonic() - 1000]
        code, body = self._req("POST", "/api/switch", {"to": "llama-qwen4"}, token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(body["state"], "already_running")
        self.assertNotIn("kind", body)
        self.assertEqual(set(body), {"state", "model", "unit", "detail"})

    def test_a_real_switch_is_still_202_with_a_job(self):
        code, body = self._req("POST", "/api/switch", {"to": "llama-qwen4"}, token=self.TOKEN)
        self.assertEqual(code, 202)
        self.assertEqual(body["job"]["kind"], "switch")

    def test_catalog_endpoint_shows_the_boot_mode(self):
        code, body = self._req("GET", "/api/catalog", token=self.TOKEN)
        self.assertEqual(code, 200)
        self.assertFalse(body["boot_default_changes"])
        self.assertEqual(len(body["models"]), 2)

    def test_only_the_pages_own_addresses_may_ask(self):
        def ask(origin):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/catalog", headers={
                "Authorization": f"Bearer {self.TOKEN}", "Origin": origin})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        self.assertEqual(ask("http://localhost:8093"), 200)
        self.assertEqual(ask("http://192.0.2.10:8098"), 403)
        self.ctl.config_path.write_text('allowed_origins = ["http://192.0.2.10:8098"]\n' + SECOND)
        self.assertEqual(ask("http://192.0.2.10:8098"), 200)
        self.assertEqual(ask("http://evil.example"), 403)

    def test_no_token_is_401(self):
        self.assertEqual(self._req("POST", "/api/switch", {"to": "llama-qwen4"})[0], 401)


class BindTests(unittest.TestCase):
    """[bind] decides where the service listens — in every mode, real included.

    Server() is patched, so nothing actually binds: the test only checks the
    address main() would hand it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rig-switch-bind-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / "cfg.toml"
        self.token = Path(self.tmp.name) / "token"
        self.token.write_text("bind-test-token\n")

    def address(self, extra=()):
        import contextlib
        import io
        with _mock.patch.object(rig_switch, "Server") as srv:
            with contextlib.redirect_stdout(io.StringIO()):
                rig_switch.main(["--mock", "--config", str(self.cfg),
                                 "--token-file", str(self.token), *extra])
        return srv.call_args[0][0]

    def test_default_is_loopback(self):
        self.cfg.write_text("machine = \"x\"\n")
        self.assertEqual(self.address(), ("127.0.0.1", rig_switch.BIND_PORT))

    def test_bind_applies_without_mock(self):
        """The real service (no --mock, --dry-run) must honour [bind] too:
        a second machine listens on 0.0.0.0:8093 so that a gateway can reach it."""
        self.cfg.write_text('bind = "0.0.0.0"\n')
        self.assertEqual(self.address(["--dry-run"]), ("0.0.0.0", rig_switch.BIND_PORT))
        # and the mock, which is free to listen anywhere, agrees
        self.assertEqual(self.address(), ("0.0.0.0", rig_switch.BIND_PORT))

    def test_another_address_is_taken_as_it_is(self):
        self.cfg.write_text('bind = "192.0.2.20"\n')
        self.assertEqual(self.address(["--dry-run"]), ("192.0.2.20", rig_switch.BIND_PORT))

    def test_bogus_bind_falls_back_to_loopback(self):
        self.cfg.write_text("bind = 8093\n")
        self.assertEqual(self.address(["--dry-run"]), ("127.0.0.1", rig_switch.BIND_PORT))


if __name__ == "__main__":
    unittest.main()