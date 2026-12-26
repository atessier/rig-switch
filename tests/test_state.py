#!/usr/bin/env python3
"""Tests for the state rig-switch reports.

A fake engine and a fake Caddy, on free loopback ports, stand in for Strata's two
doors: `local_port` answers without a key, `port` / health_url answers 401 without
one. systemd is faked; the HTTP probes are the real System's.

Run:  /usr/bin/python3.12 -m unittest discover -s tests
"""
import http.server
import json
import re
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock as _mock

import rig_switch

KEY = "a-fake-key-for-the-tests"


class Door:
    """An HTTP server that answers every GET with `code`; 200 to who gives `key`."""

    def __init__(self, code=200, key=None):
        self.code, self.key, self.asked = code, key, []
        door = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                door.asked.append(self.path)
                known = door.key and self.headers.get("Authorization") == f"Bearer {door.key}"
                body = b'{"data": []}'
                self.send_response(200 if known else door.code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeUnits(rig_switch.System):
    """The real HTTP probes, and a systemd that is a dict."""

    def __init__(self, **units):
        super().__init__(echo=lambda s: None)
        self.units, self.calls, self.slept = units, [], 0

    def unit_state(self, unit):
        return self.units.get(unit, "inactive"), "disabled"

    def unit_exists(self, unit):
        return self.units.get(unit) != "not-found"

    def systemctl(self, action, unit):
        self.calls.append((action, unit))
        if action in ("start", "stop"):
            self.units[unit] = "active" if action == "start" else "inactive"
        return True, ""

    def sleep(self, s):
        self.slept += 1
        if self.slept > 3:
            raise RuntimeError("still waiting for the engine")

    def port_open(self, port):
        return False

    def journal_tail(self, unit, n=20):
        return []

    def file_tail(self, path, n=20):
        return []

    def gpu(self, bus):
        return {}

    def memory(self):
        return {}


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-state-"))
        self.n = 0

    def door(self, *args, **kw):
        d = Door(*args, **kw)
        self.addCleanup(d.close)
        return d

    def closed_port(self):
        d = Door()
        d.close()
        return d.port

    def controller(self, port, local_port=None, key_file=None, path="/v1/models", **units):
        self.n += 1
        cfg = self.tmp / f"cfg-{self.n}.toml"
        cfg.write_text(f"""
[[models]]
id = "strata"
engine = "strata"
unit = "strata"
port = {port}
{f"local_port = {local_port}" if local_port else ""}
health_url = "http://127.0.0.1:{port}{path}"
key_file = "{key_file or self.tmp / 'not-readable'}"
""")
        system = FakeUnits(**units)
        return rig_switch.Controller(system, cfg), system

    @staticmethod
    def state(ctl):
        return ctl.catalog()["models"][0]["state"]

    def test_the_live_strata_entry_is_running(self):
        """Caddy on `port` wants a key, Strata answers on
        `local_port`, and the service cannot read the key."""
        caddy, engine = self.door(401, key=KEY), self.door()
        ctl, system = self.controller(caddy.port, engine.port, strata="active")
        item = ctl.status()["items"]["strata"]
        self.assertTrue(item["healthy"], item["health"])
        self.assertEqual(self.state(ctl), "active")
        self.assertEqual(ctl.switch("strata", wait=True)["state"], "already_running")
        self.assertEqual(system.calls, [])
        self.assertEqual(caddy.asked, [])               # never through the keyed door
        self.assertEqual(set(engine.asked) - {"/metrics"}, {"/v1/models"})

    def test_a_switch_to_it_ends_well(self):
        caddy, engine = self.door(401), self.door()
        ctl, _ = self.controller(caddy.port, engine.port)
        job = ctl.switch("strata", wait=True)
        self.assertEqual(job["state"], "ok", job["lines"])
        self.assertIsNotNone(ctl.hold_until())

    def test_a_door_that_wants_a_key_is_not_down(self):
        for code in (401, 403):
            ctl, _ = self.controller(self.door(code).port, strata="active")
            item = ctl.status()["items"]["strata"]
            self.assertTrue(item["healthy"], item["health"])
            self.assertIn(str(code), item["health"])
            self.assertEqual(self.state(ctl), "active")

    def test_the_door_in_front_does_not_vouch_for_the_engine(self):
        """Caddy answers whether Strata is up or not."""
        for code in (200, 401):
            ctl, _ = self.controller(self.door(code).port, self.closed_port(), strata="active")
            self.assertEqual(self.state(ctl), "starting")
            self.assertFalse(ctl.status()["items"]["strata"]["healthy"])
            self.assertEqual(ctl.switch("strata", wait=True)["state"], "starting")

    def test_running_takes_the_unit_and_the_engine(self):
        up, loading = self.door(), self.door(503)
        for unit, engine, state in (
                ("active", up, "active"), ("active", loading, "starting"),
                ("reloading", up, "active"), ("activating", loading, "starting"),
                ("activating", up, "starting"),         # the door is shared: may be another's
                ("inactive", up, "inactive"), ("deactivating", up, "inactive"),
                ("failed", up, "inactive"), ("not-found", up, "missing"),
                ("unknown", up, "unknown")):            # systemctl did not answer
            ctl, _ = self.controller(engine.port, strata=unit)
            self.assertEqual(self.state(ctl), state, (unit, engine.code))
            self.assertEqual(ctl.status()["items"]["strata"]["state"], state)

    def test_a_unit_that_is_activating_is_not_switched_to_again(self):
        ctl, system = self.controller(self.closed_port(), strata="activating")
        self.assertEqual(ctl.switch("strata", wait=True)["state"], "starting")
        self.assertEqual(system.calls, [])

    def test_the_health_path_is_kept_on_the_local_port(self):
        engine = self.door()
        ctl, _ = self.controller(self.door(401).port, engine.port, path="/health", strata="active")
        self.assertEqual(self.state(ctl), "active")
        self.assertEqual(engine.asked, ["/health"])


class WordsTests(unittest.TestCase):
    """What rig-gateway and the AI UI menu read, over HTTP: they know these words."""

    def test_the_catalogue_says_every_word_and_the_readme_has_them_all(self):
        up, loading = Door(), Door(503)
        self.addCleanup(up.close)
        self.addCleanup(loading.close)
        units = {"active": ("active", up), "starting": ("active", loading),
                 "inactive": ("failed", up), "missing": ("not-found", up),
                 "unknown": ("unknown", up)}
        tmp = Path(tempfile.mkdtemp(prefix="rig-switch-words-"))
        (tmp / "token").write_text("t\n")
        (tmp / "cfg.toml").write_text("".join(
            f'[[models]]\nid = "{word}"\nunit = "{word}"\nport = {door.port}\n'
            for word, (_, door) in units.items()))
        ctl = rig_switch.Controller(FakeUnits(**{w: u for w, (u, _) in units.items()}),
                                    tmp / "cfg.toml")
        srv = rig_switch.Server(("127.0.0.1", 0), rig_switch.make_handler(
            ctl, rig_switch.TokenFile(tmp / "token")))
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        def get(path):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}",
                                         headers={"Authorization": "Bearer t"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        words = {m["id"]: m["state"] for m in get("/api/catalog")["models"]}
        self.assertEqual(words, {w: w for w in units})
        self.assertEqual({k: i["state"] for k, i in get("/api/status")["items"].items()}, words)
        self.assertEqual(set(words), set(rig_switch.STATES))
        readme = (Path(rig_switch.__file__).parent / "README.md").read_text()
        self.assertEqual(re.findall(r"^\| `(\w+)` \|", readme, re.M), list(rig_switch.STATES))


class StartLimitTests(unittest.TestCase):
    """systemd refuses a unit that was started too often (StartLimitBurst) until
    `systemctl reset-failed`: rig-switch says that before every start."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rig-switch-limit-"))

    def controller(self, reset_works=True):
        class Limited(rig_switch.MockSystem):
            limited = {"strata", "sd-image"}

            def systemctl(self, action, unit):
                if action == "reset-failed":
                    self.calls.append((action, unit))
                    if not reset_works:
                        return False, "sudo: a password is required"
                    self.limited = self.limited - {unit}
                    return True, ""
                if action == "start" and unit in self.limited:
                    self.calls.append((action, unit))
                    return False, "start-limit-hit"
                return super().systemctl(action, unit)
        system = Limited(echo=lambda s: None, start_delay=0.0, tick=0.001)
        system.units["sd-image"][0] = "inactive"
        return rig_switch.Controller(system, self.tmp / "none.toml"), system

    def test_a_unit_at_its_start_limit_is_started(self):
        for what, unit in ((lambda c: c.switch("strata", wait=True, keep_default=True), "strata"),
                           (lambda c: c.images(True, wait=True), "sd-image")):
            ctl, system = self.controller()
            job = what(ctl)
            self.assertEqual(job["state"], "ok", job["lines"])
            at = system.calls.index(("start", unit))
            self.assertEqual(system.calls[at - 1], ("reset-failed", unit))
            self.assertEqual(sum("reset-failed" in l for l in job["lines"]), 1)

    def test_a_reset_that_fails_is_one_line_and_the_start_goes_on(self):
        ctl, system = self.controller(reset_works=False)
        system.limited = set()
        job = ctl.switch("strata", wait=True, keep_default=True)
        self.assertEqual(job["state"], "ok", job["lines"])
        said = [l for l in job["lines"] if "reset-failed" in l]
        self.assertEqual(len(said), 1)
        self.assertIn("ignored: sudo: a password is required", said[0])

    def test_a_reset_that_cannot_be_run_at_all_is_ignored_too(self):
        ctl, system = self.controller()
        system.limited, real = set(), system.systemctl

        def broken(action, unit):
            if action == "reset-failed":
                raise OSError("no sudo here")
            return real(action, unit)
        with _mock.patch.object(system, "systemctl", broken):
            self.assertEqual(ctl.switch("strata", wait=True)["state"], "ok")

    def test_the_command_is_the_one_sudoers_allows(self):
        done = _mock.Mock(returncode=0, stdout="", stderr="")
        with _mock.patch.object(rig_switch.subprocess, "run", return_value=done) as run:
            rig_switch.System().systemctl("reset-failed", "strata")
        self.assertEqual(run.call_args[0][0], ["/usr/bin/sudo", "-n", "/usr/bin/systemctl",
                                               "reset-failed", "strata"])

    def test_nothing_is_reset_when_nothing_is_started(self):
        ctl, system = self.controller()
        ctl.switch("qwen", wait=True)           # runs already
        ctl.images(False, wait=True)
        self.assertNotIn("reset-failed", [a for a, _ in system.calls])


if __name__ == "__main__":
    unittest.main()
