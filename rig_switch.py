#!/usr/bin/python3.12
"""rig-switch: a small switch page and API for a machine that serves local models.

Shows what runs on each GPU and switches between the chat models that share one.
Each model is a systemd unit; which ones there are is up to the config file.
Listens on 127.0.0.1:8093 unless the config says otherwise.

Standard library only. The only privileged calls are
    sudo -n /usr/bin/systemctl start|stop|enable|disable|reset-failed <unit of a model>
(argument lists, only units of the config; /etc/sudoers.d must allow them).

    rig_switch.py                       serve
    rig_switch.py --dry-run             serve, but print privileged calls instead of running them
    rig_switch.py --mock                serve a made-up machine (tests, trying the page)
    rig_switch.py --dry-run --status    print the status JSON once and exit
    rig_switch.py --dry-run --switch ID [--force] [--keep-default]
    rig_switch.py --dry-run --images on|off [--force]

Config (TOML; ~/.config/rig-ui/rig-switch.toml or --config), read again at every use.
examples/two-cards.toml is a commented one. With a setting that is not listed here it does not
start, and names it. One that appears in the file later is a warning, and a model that has one
counts as restricted until it is gone:

    machine             the machine's name, for the API
    bind                the interface to listen on (default 127.0.0.1); read at start
    allowed_origins     addresses the page is opened at, as in "http://192.0.2.10:8098",
                        besides http://127.0.0.1:8093 and http://localhost:8093. A browser
                        on any other address is refused
    min_hold_s          (default 600) /api/switch is refused with 409 {"error":"hold",...}
                        while the last successful switch is younger than this; --switch by
                        hand is exempt. The time is kept in $STATE_DIRECTORY/state.json, or
                        next to the config, so the hold survives a restart. A state file that
                        cannot be written never fails a switch: the job logs a warning
    boot_default_changes  (default true) a switch also enables the target and disables the
                        others, so a reboot comes back with the same model. false: a switch
                        only starts and stops, whatever the client asks
    ram_rule            (default true) ask before image servers run next to a Strata model
    strata_stops_sd_image  (default false) switching to a Strata model stops them first
    [gpus]              card name = "PCI bus", for nvidia-smi. A card that is only named by
                        a model works too, without readings
    [[models]]          id, unit, engine (llama.cpp, strata, sd.cpp), and optional: label,
                        gpu (default: the first card), port, local_port, health_url,
                        busy_url, key_file, log_file, start_timeout, is_chat, restricted,
                        family, vision

Chat models with the same gpu exclude each other: switching to one stops the others first.
An entry with a local_port is asked there whether it is up, never at port or health_url,
which may be a door that wants a key. key_file is a path; the key is read when it is needed
and never logged. log_file is a log whose end is shown when a switch fails. vision says that
the model reads images; a client never guesses that from the name.

GET /api/catalog (token required) reports the machine, the engines, the models with their
state (Controller._state), hold_until, boot_default_changes and the gpus. Switching to a
model that is already up answers 200 {"state":"already_running"}, or {"state":"starting"}
while it still loads, without a job; a real switch is 202 {"job":...}.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hmac
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
BIND_HOST, BIND_PORT = "127.0.0.1", 8093
LOCAL_ORIGINS = (f"http://127.0.0.1:{BIND_PORT}", f"http://localhost:{BIND_PORT}")
_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+$")

SUDO = "/usr/bin/sudo"
SYSTEMCTL = "/usr/bin/systemctl"
JOURNALCTL = "/usr/bin/journalctl"
NVIDIA_SMI = "/usr/bin/nvidia-smi"

ACTIONS = frozenset({"start", "stop", "enable", "disable", "reset-failed"})
# systemd unit names we allow through: must start with a letter or digit, so
# something like "--no-block" can never be mistaken for a systemctl flag.
_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@_.:-]*$")

# The words for a model's state (Controller._state). rig-gateway and the AI UI menu
# go by them; README.md says what each means.
STATES = ("active", "starting", "inactive", "missing", "unknown")

DEFAULT_CONFIG = HOME / ".config/rig-ui/rig-switch.toml"
DEFAULT_TOKEN = HOME / ".config/rig-ui/token"
STATIC_DIR = Path(__file__).resolve().parent / "static"

DEFAULT_GPU = "gpu0"    # the card of a model that names none, in a config without [gpus]

# The machine of --mock: its name when the config gives none, and the rest when it lists no models.
DEMO_MACHINE = "main-rig"
DEMO_GPUS = {"gpu0": "00000000:01:00.0", "gpu1": "00000000:04:00.0"}
DEMO_MODELS = (
    {"id": "qwen", "label": "Chat model A", "engine": "llama.cpp", "unit": "qwen",
     "gpu": "gpu0", "port": 8090},
    {"id": "strata", "label": "Chat model B", "engine": "strata", "unit": "strata",
     "gpu": "gpu0", "port": 8094, "local_port": 8096, "start_timeout": 600},
    {"id": "unc", "label": "Chat model C restricted", "engine": "llama.cpp", "unit": "qwen-unc",
     "gpu": "gpu0", "port": 8090, "restricted": True},
    {"id": "images", "label": "Image server", "engine": "sd.cpp", "unit": "sd-image",
     "gpu": "gpu1", "port": 8091, "health_url": "http://127.0.0.1:8091/", "is_chat": False},
)

SETTINGS = frozenset(("machine", "bind", "allowed_origins", "min_hold_s", "boot_default_changes", "ram_rule",
                      "strata_stops_sd_image", "gpus", "models"))
MODEL_SETTINGS = frozenset(("id", "unit", "engine", "label", "gpu", "port", "local_port", "health_url", "busy_url",
                            "key_file", "log_file", "start_timeout", "is_chat", "restricted", "family", "vision"))

_SECRETISH = re.compile(r"(?i)(bearer\s+|api[-_ ]?key[\"'=: ]+|x-api-key[\"': ]+)\S+")


def redact(line: str) -> str:
    """Log lines go to the page; never let something that looks like a key through."""
    return _SECRETISH.sub(lambda m: m.group(1) + "<redacted>", line)


def _clean_gpus(raw, warnings: list) -> dict:
    """[gpus] name -> PCI bus. Only non-empty string pairs."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, str) and v.strip() and str(k).strip():
            out[str(k).strip()] = v.strip()
        else:
            warnings.append(f"gpus {k}: needs a name and a PCI bus string; ignored")
    return out


def _normalize_model(raw, warnings: list, default_gpu: str = DEFAULT_GPU) -> dict | None:
    """One [[models]] entry -> a complete item dict, or None when unusable."""
    if not isinstance(raw, dict):
        warnings.append("a models entry is not a table; skipped")
        return None
    mid = str(raw.get("id") or "").strip()
    unit = str(raw.get("unit") or "").strip()
    if not mid or not _UNIT_RE.match(unit):
        warnings.append(f"model {mid or unit or '?'}: needs an id and a valid unit; skipped")
        return None
    engine = raw.get("engine", "llama.cpp")
    if engine not in ("strata", "llama.cpp", "sd.cpp"):
        warnings.append(f"model {mid}: unknown engine {engine!r}; skipped")
        return None
    port = raw.get("port")
    port = port if isinstance(port, int) and not isinstance(port, bool) and port > 0 else 8080
    local_port = raw.get("local_port")
    if not (isinstance(local_port, int) and not isinstance(local_port, bool) and local_port > 0):
        local_port = None
    busy_url = raw.get("busy_url") or (
        f"http://127.0.0.1:{local_port or port}/metrics" if engine == "strata"
        else f"http://127.0.0.1:{local_port or port}/slots")
    key_file = raw.get("key_file")
    key_file = Path(os.path.expanduser(str(key_file))) if key_file else None
    log_file = raw.get("log_file")
    log_file = Path(os.path.expanduser(str(log_file))) if log_file else None
    timeout = raw.get("start_timeout")
    timeout = timeout if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0 else 300
    return {
        "id": mid,
        "label": str(raw.get("label") or mid),
        "engine": engine,
        "unit": unit,
        "gpu": str(raw.get("gpu") or default_gpu),
        "port": port,
        "local_port": local_port,
        "health_url": str(raw.get("health_url") or f"http://127.0.0.1:{port}/v1/models"),
        "busy_url": str(busy_url),
        "key_file": key_file,
        "log_file": log_file,
        "start_timeout": timeout,
        # A setting that is not known may be this one by another name: then it is taken as set.
        "restricted": bool(raw.get("restricted", False)) or not (MODEL_SETTINGS | SETTINGS).issuperset(raw),
        "is_chat": bool(raw.get("is_chat", True)),
        # Optional free-form family ("my-family"): a gateway can offer a
        # family instead of a model and pick any running member of it.
        "family": (str(raw["family"]).strip() or None) if raw.get("family") else None,
        # Optional: this model can read images. False when the entry leaves it
        # out — a client shows no upload for a model that has not said it can.
        "vision": bool(raw.get("vision", False)),
    }


def probe_url(model: dict) -> str:
    """Where to ask whether the engine answers: on local_port, the engine's own,
    when the entry sets one. `port` and health_url may lead to a door in front of
    it, which wants a key and answers whether the engine is up or not."""
    if not model.get("local_port"):
        return model["health_url"]
    path = urllib.parse.urlsplit(model["health_url"]).path or "/v1/models"
    return f"http://127.0.0.1:{model['local_port']}{path}"


def load_config(path: Path) -> dict:
    cfg = {"ram_rule": True, "strata_stops_sd_image": False, "min_hold_s": 600,
           "machine": socket.gethostname() or "rig", "bind": BIND_HOST,
           "boot_default_changes": True, "allowed_origins": frozenset(LOCAL_ORIGINS),
           "gpus": {}, "models": [], "unknown_settings": []}
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        cfg["config_warnings"] = [f"there is no config file {path}"]
        return cfg
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        # Only the parser's message, never the file contents.
        cfg["config_error"] = str(e)
        return cfg
    unknown, misplaced = [str(k) for k in data if k not in SETTINGS], []
    for n, raw in enumerate(data["models"] if isinstance(data.get("models"), list) else [], 1):
        if isinstance(raw, dict):
            for k in raw:
                if k not in MODEL_SETTINGS:     # one of the machine's, written below a [[models]], is no other name of one
                    (misplaced if k in SETTINGS else unknown).append(f"{k} (in [[models]] {raw.get('id') or n})")
    cfg["unknown_settings"] = unknown       # main() does not start with one
    for key in ("ram_rule", "strata_stops_sd_image"):
        if isinstance(data.get(key), bool):
            cfg[key] = data[key]
    hold = data.get("min_hold_s")
    if isinstance(hold, (int, float)) and not isinstance(hold, bool) and hold >= 0:
        cfg["min_hold_s"] = float(hold)
    machine = data.get("machine")
    if isinstance(machine, str) and machine.strip():
        cfg["machine"] = machine.strip()
        cfg["machine_named"] = True
    warnings: list = [f"unknown setting: {u}" for u in unknown]
    warnings += [f"ignored: {u} belongs above the first table" for u in misplaced]
    # Which interface to listen on. A rig-switch on a second machine binds
    # 0.0.0.0 and lets the firewall decide who may reach it (deploy/INSTALL.md).
    bind = data.get("bind")
    if isinstance(bind, str) and bind.strip():
        cfg["bind"] = bind.strip()
    elif bind is not None:
        warnings.append("bind: must be a string; using 127.0.0.1")
    # May a switch change the boot default (systemctl enable/disable)? false
    # makes every switch a keep_default switch, whatever the client asks.
    changes = data.get("boot_default_changes")
    if isinstance(changes, bool):
        cfg["boot_default_changes"] = changes
    elif changes is not None:
        warnings.append("boot_default_changes: must be true or false; using true")
    origins = data.get("allowed_origins")
    if origins is not None:
        good = []
        for o in origins if isinstance(origins, list) else [origins]:
            o = o.strip().rstrip("/").lower() if isinstance(o, str) else ""
            if _ORIGIN_RE.match(o):
                good.append(o)
            else:
                warnings.append("allowed_origins: must be a list of addresses like "
                                "\"http://192.0.2.10:8098\"; one is ignored")
        cfg["allowed_origins"] = frozenset(good) | frozenset(LOCAL_ORIGINS)
    raw_gpus = data.get("gpus")
    if raw_gpus is not None:
        gpus = _clean_gpus(raw_gpus, warnings)
        if gpus:
            cfg["gpus"] = gpus
        elif not isinstance(raw_gpus, dict):
            warnings.append("[gpus]: not a table of name = \"pci bus\"; ignored")
    raw_models = data.get("models")
    if isinstance(raw_models, list) and raw_models:
        models, seen = [], set()
        for raw in raw_models:
            m = _normalize_model(raw, warnings, next(iter(cfg["gpus"]), DEFAULT_GPU))
            if m is None:
                continue
            if m["id"] in seen:
                warnings.append(f"model {m['id']}: duplicate id; skipped")
                continue
            seen.add(m["id"])
            models.append(m)
        cfg["models"] = models
    cfg["config_warnings"] = warnings
    return cfg


# --------------------------------------------------------------------------- system access

class System:
    """The real machine. Read-only probes always run; privileged calls obey dry_run."""

    def __init__(self, dry_run: bool = False, echo=print):
        self.dry_run = dry_run
        self.echo = echo
        self.mock = False
        self.demo_models: tuple = ()    # what the mock shows without [[models]]
        self.demo_gpus: dict = {}

    # -- systemd
    def unit_state(self, unit: str) -> tuple[str, str]:
        if not _UNIT_RE.match(unit):
            raise ValueError(f"not allowed unit: {unit}")
        active = self._run([SYSTEMCTL, "is-active", unit]).strip() or "unknown"
        enabled = self._run([SYSTEMCTL, "is-enabled", unit]).strip() or "unknown"
        return active, enabled

    def systemctl(self, action: str, unit: str) -> tuple[bool, str]:
        if action not in ACTIONS or not _UNIT_RE.match(unit):
            raise ValueError(f"not allowed: {action} {unit}")
        argv = [SUDO, "-n", SYSTEMCTL, action, unit]
        if self.dry_run:
            self.echo("[dry-run] would run: " + " ".join(argv))
            return True, "dry-run"
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return False, f"timed out: systemctl {action} {unit}"
        out = (p.stdout + p.stderr).strip()
        return p.returncode == 0, out

    def unit_exists(self, unit: str) -> bool:
        """Is the unit installed? systemctl reports LoadState=not-found for a
        unit with no unit file. A failed probe (empty output) must not claim
        missing: only an explicit not-found means missing (fail-open)."""
        if not _UNIT_RE.match(unit):
            return False
        out = self._run([SYSTEMCTL, "show", unit, "-p", "LoadState", "--value"], timeout=10).strip()
        if not out:
            return True
        return out != "not-found"

    def adopt(self, models: list[dict], gpus: dict) -> None:
        """Real system: nothing to adopt; the mock uses this to learn the catalogue."""

    def journal_tail(self, unit: str, n: int = 20) -> list[str]:
        if not _UNIT_RE.match(unit):
            return []
        out = self._run([JOURNALCTL, "-u", unit, "-n", str(n), "--no-pager", "-o", "short"], timeout=10)
        return [redact(l) for l in out.splitlines()]

    def file_tail(self, path: Path, n: int = 20) -> list[str]:
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 64 * 1024))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return []
        return [redact(l) for l in lines[-n:]]

    # -- HTTP probes
    @staticmethod
    def _read_key(path: Path | None) -> str | None:
        if path is None:
            return None
        try:
            return path.read_text().strip() or None
        except OSError:
            return None

    def http_get(self, url: str, key_file: Path | None, timeout: float = 3.0) -> tuple[int | None, bytes, str]:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        key = self._read_key(key_file)
        if key:
            req.add_header("Authorization", "Bearer " + key)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(256 * 1024), ""
        except urllib.error.HTTPError as e:
            return e.code, b"", f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            reason = getattr(e, "reason", e)
            return None, b"", str(reason)[:120]

    def health(self, model: dict) -> tuple[bool, str]:
        """Does the engine answer? A 401 or 403 is an answer: something is up and
        wants a key that this service does not have."""
        code, _, err = self.http_get(probe_url(model), model["key_file"])
        if code == 200:
            return True, "200"
        if code in (401, 403):
            return True, f"{code} (answers, but wants a key)"
        return False, err or f"HTTP {code}"

    def chat_busy(self, model: dict) -> tuple[bool | None, str]:
        """Rule 4: is a chat in progress? (True, False, or None = could not tell).
        Driven by the model's busy_url and engine, not hard-coded ids."""
        url = model.get("busy_url")
        if not url:
            return None, "no busy endpoint configured"
        code, body, err = self.http_get(url, model["key_file"])
        if code != 200:
            return None, err or f"HTTP {code}"
        if model.get("engine") == "strata":
            try:
                live = json.loads(body).get("live") or {}
            except (ValueError, AttributeError):
                return None, "unreadable metrics"
            running = live.get("running") or 0
            if live.get("state") in ("reading", "generating") or (isinstance(running, int) and running > 0):
                return True, f"a request is {live.get('state') or 'running'}"
            return False, "idle"
        try:
            slots = json.loads(body)
            busy = [s.get("id") for s in slots if s.get("is_processing")]
        except (ValueError, AttributeError, TypeError):
            return None, "unreadable slots"
        return (True, f"{len(busy)} of {len(slots)} slots busy") if busy else (False, "idle")

    def port_open(self, port: int) -> bool:
        with socket.socket() as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", port)) == 0

    # -- hardware
    def gpu(self, bus: str) -> dict:
        out = self._run([NVIDIA_SMI, "--query-gpu=name,memory.used,memory.total,temperature.gpu,power.draw",
                         "--format=csv,noheader,nounits", "-i", bus], timeout=10)
        parts = [p.strip() for p in out.strip().split(",")]
        if len(parts) != 5:
            return {"bus": bus, "error": "nvidia-smi gave no answer"}

        def num(v):
            try:
                return round(float(v), 1)
            except ValueError:
                return None
        return {"bus": bus, "name": parts[0], "mem_used_mb": num(parts[1]), "mem_total_mb": num(parts[2]),
                "temp_c": num(parts[3]), "power_w": num(parts[4])}

    def memory(self) -> dict:
        info = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0]) // 1024
        except (OSError, ValueError):
            return {"error": "no /proc/meminfo"}
        return {"total_mb": info.get("MemTotal"), "available_mb": info.get("MemAvailable"),
                "swap_total_mb": info.get("SwapTotal"),
                "swap_used_mb": (info.get("SwapTotal", 0) - info.get("SwapFree", 0))}

    @staticmethod
    def _run(argv: list[str], timeout: float = 10) -> str:
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def sleep(self, s: float):
        time.sleep(s)


class MockSystem(System):
    """A fake machine for tests and for trying the page. Nothing real is touched."""

    def __init__(self, echo=print, start_delay: float = 2.0, tick: float = 1.0):
        super().__init__(dry_run=False, echo=echo)
        self.mock = True
        self.start_delay = start_delay
        self.tick = tick
        self.lock = threading.Lock()
        self.demo_models, self.demo_gpus = DEMO_MODELS, DEMO_GPUS
        self.units = {"qwen": ["active", "enabled", 0.0], "strata": ["inactive", "disabled", 0.0],
                      "sd-image": ["active", "enabled", 0.0], "qwen-unc": ["inactive", "disabled", 0.0]}
        self.busy = {"qwen": False, "strata": False}
        self.fail = set()          # units whose start fails
        self.never_healthy = set() # units that start but never answer
        self.not_installed = set() # units systemd would report as LoadState=not-found
        self.calls: list[tuple[str, str]] = []
        self.adopt([_normalize_model(m, []) for m in DEMO_MODELS], DEMO_GPUS)

    def adopt(self, models, gpus):
        """Learn a [[models]] catalogue: unit->gpu, chat vs non-chat per gpu, strata-engine units."""
        with self.lock:
            self.unit_gpu, self.chat_by_gpu, self.other_by_gpu = {}, {}, {}
            self.strata_units, self.cards = set(), dict(gpus)
            for m in models:
                unit = m["unit"]
                gpu = m["gpu"]
                self.unit_gpu[unit] = gpu
                self.units.setdefault(unit, ["inactive", "disabled", 0.0])
                if m.get("is_chat", True):
                    self.chat_by_gpu.setdefault(gpu, set()).add(unit)
                else:
                    self.other_by_gpu.setdefault(gpu, set()).add(unit)
                if m.get("engine") == "strata":
                    self.strata_units.add(unit)

    def _unit(self, unit):
        """State triple; unknown units start inactive (adopted ones are pre-seeded)."""
        return self.units.setdefault(unit, ["inactive", "disabled", 0.0])

    def unit_state(self, unit):
        with self.lock:
            a, e, _ = self._unit(unit)
            return a, e

    def unit_exists(self, unit):
        with self.lock:
            return unit not in self.not_installed

    def systemctl(self, action, unit):
        if action not in ACTIONS or not _UNIT_RE.match(unit):
            raise ValueError(f"not allowed: {action} {unit}")
        with self.lock:
            self.calls.append((action, unit))
            u = self._unit(unit)
            if action == "start":
                if unit in self.fail:
                    u[0] = "failed"
                    return False, f"Job for {unit}.service failed."
                # Conflicts=: only one chat model per GPU; starting one stops the others on it
                gpu = self.unit_gpu.get(unit, DEFAULT_GPU)
                for other in self.chat_by_gpu.get(gpu, set()) - {unit}:
                    self._unit(other)[0] = "inactive"
                if u[0] != "active":
                    u[0], u[2] = "active", time.monotonic()
            elif action == "stop":
                u[0] = "inactive"
            elif action == "reset-failed":
                u[0] = "inactive" if u[0] == "failed" else u[0]
            elif action == "enable":
                u[1] = "enabled"
            elif action == "disable":
                u[1] = "disabled"
        return True, ""

    def health(self, model):
        unit = model["unit"]
        with self.lock:
            a, _, since = self._unit(unit)
        if a != "active":
            return False, "connection refused"
        if unit in self.never_healthy or time.monotonic() - since < self.start_delay:
            return False, "loading (503)"
        return True, "200"

    def chat_busy(self, model):
        return (True, "1 of 2 slots busy") if self.busy.get(model["id"]) else (False, "idle")

    def journal_tail(self, unit, n=20):
        return [f"mock journal line {i} for {unit}" for i in range(3)]

    def file_tail(self, path, n=20):
        return ["mock engine log line"]

    def port_open(self, port):
        return False

    def gpu(self, bus):
        with self.lock:
            name = next((n for n, b in self.cards.items() if b == bus), None)
            used = 300.0
            if name and any(self.units.get(u, ["inactive"])[0] == "active" for u in self.chat_by_gpu.get(name, ())):
                used = 15400.0
            if name and any(self.units.get(u, ["inactive"])[0] == "active" for u in self.other_by_gpu.get(name, ())):
                used = max(used, 5200.0)
        total = 16380.0 if name == next(iter(self.cards), None) else 8192.0
        return {"bus": bus, "name": "mock GPU", "mem_used_mb": used, "mem_total_mb": total, "temp_c": 40.0, "power_w": 20.0}

    def memory(self):
        with self.lock:
            strata = any(self.units.get(u, ["inactive"])[0] == "active" for u in self.strata_units)
        return {"total_mb": 47000, "available_mb": 4000 if strata else 30000, "swap_total_mb": 8192, "swap_used_mb": 0}

    def sleep(self, s):
        time.sleep(min(s, self.tick))


# --------------------------------------------------------------------------- jobs and rules

class Job:
    def __init__(self, kind: str, target: str):
        self.id = f"{int(time.time())}-{kind}-{target}"
        self.kind, self.target = kind, target
        self.state = "running"
        self.lines: list[str] = []
        self.logs: list[str] = []
        self.hint: str | None = None
        self.started = time.time()
        self.finished: float | None = None
        self._lock = threading.Lock()

    def line(self, msg: str):
        with self._lock:
            self.lines.append(f"{time.strftime('%H:%M:%S')} {msg}")

    def done(self, ok: bool):
        with self._lock:
            self.state = "ok" if ok else "failed"
            self.finished = time.time()

    def to_dict(self) -> dict:
        with self._lock:
            return {"id": self.id, "kind": self.kind, "target": self.target, "state": self.state,
                    "lines": list(self.lines), "logs": list(self.logs), "hint": self.hint,
                    "started": self.started, "finished": self.finished}


class Refused(Exception):
    def __init__(self, code: int, body: dict):
        super().__init__(body.get("error"))
        self.code, self.body = code, body


class Controller:
    def __init__(self, system: System, config_path: Path = DEFAULT_CONFIG):
        self.sys = system
        self.config_path = config_path
        self._lock = threading.Lock()
        self.job: Job | None = None
        self._status_cache: tuple[float, dict] | None = None
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        self._last_switch: dict | None = self._load_state()

    # -- minimum hold after a switch
    @property
    def state_path(self) -> Path:
        """Where the last-switch time is persisted.

        $STATE_DIRECTORY/state.json when that environment variable is set
        (and non-empty), otherwise next to the config file.
        """
        env_dir = os.environ.get("STATE_DIRECTORY", "").strip()
        if env_dir:
            return Path(env_dir) / "state.json"
        return self.config_path.with_name(self.config_path.stem + ".state.json")

    def _load_state(self) -> dict | None:
        try:
            data = json.loads(self.state_path.read_text())
            ls = data.get("last_switch")
            if isinstance(ls, dict) and isinstance(ls.get("finished"), (int, float)):
                return ls
        except (OSError, ValueError):
            pass
        return None

    def _record_switch(self, target: str, job: Job | None = None):
        """Remember when the last successful switch finished (memory + state file).

        Persistence is best-effort: a state-file problem (missing
        $STATE_DIRECTORY, read-only location, ...) must never fail the switch.
        The hold stays in memory for this process; the job gets a warning line.
        """
        self._last_switch = {"finished": time.time(), "target": target}
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp.write_text(json.dumps({"last_switch": self._last_switch}))
            tmp.replace(self.state_path)
        except OSError as e:
            if job is not None:
                job.line(f"warning: could not persist the last-switch state "
                         f"({e}); the hold stays in memory only")  # persistence is best-effort; the in-memory hold still works

    @property
    def min_hold_s(self) -> float:
        return load_config(self.config_path)["min_hold_s"]

    def hold_until(self) -> float | None:
        """Epoch when the hold window ends, or None when no hold is in effect."""
        ls = self._last_switch
        if not ls:
            return None
        until = ls["finished"] + self.min_hold_s
        return until if until > time.time() else None

    def _hold_refusal(self) -> dict | None:
        """409 body while the last successful switch is younger than min_hold_s."""
        ls = self._last_switch
        if not ls or self.min_hold_s <= 0:
            return None
        until = ls["finished"] + self.min_hold_s
        if until <= time.time():
            return None
        running = ls.get("target") or "?"
        hhmm = time.strftime("%H:%M", time.localtime(until))
        return {"error": "hold", "until": until, "running": running,
                "message": f"{running} was switched to less than {self.min_hold_s:g}s ago; "
                           f"hold ends at {hhmm}"}

    @property
    def ram_rule(self) -> bool:
        return load_config(self.config_path)["ram_rule"]

    @property
    def stops_sd_image(self) -> bool:
        """Opt-in rule: switching to a Strata model stops the image servers first."""
        return load_config(self.config_path)["strata_stops_sd_image"]

    def _cfg(self) -> dict:
        """Fresh config; the mock fills in its demo machine and learns the catalogue."""
        cfg = load_config(self.config_path)
        if self.sys.mock and not cfg.get("machine_named"):
            cfg["machine"] = DEMO_MACHINE       # not this computer's own name
        if not cfg["models"] and self.sys.demo_models:
            cfg["gpus"] = cfg["gpus"] or dict(self.sys.demo_gpus)
            cfg["models"] = [_normalize_model(m, []) for m in self.sys.demo_models]
        elif not cfg["models"] and not cfg.get("config_error"):
            cfg["config_warnings"] = [*cfg.get("config_warnings", []),
                                      "the config lists no usable [[models]]: there is nothing to switch"]
        self.sys.adopt(cfg["models"], cfg["gpus"])
        return cfg

    # -- state
    def _state(self, m: dict, active: str | None = None, healthy: bool | None = None) -> str:
        """The state word of a model, for the catalogue, the status and a switch:

        "active"    its unit is active and its engine answers (System.health)
        "starting"  its unit is active and the engine does not answer, or the unit
                    is still activating. Whatever answers then is not taken for it:
                    models share a port
        "inactive"  its unit is stopped, stopping or failed
        "missing"   its unit is not installed: a stale config entry, never switchable
        "unknown"   systemctl did not say

        `active` and `healthy` are what the caller has asked already."""
        if active is None:
            active = self.sys.unit_state(m["unit"])[0]
        if active in ("active", "reloading"):
            if healthy is None:
                healthy = self.sys.health(m)[0]
            return "active" if healthy else "starting"
        if active == "activating":
            return "starting"
        if not self.sys.unit_exists(m["unit"]):
            return "missing"
        return "unknown" if active == "unknown" else "inactive"

    # -- catalogue
    def catalog(self) -> dict:
        """What the machine offers: machine name, engines, models with state (_state).

        Every entry also carries its [[models]] ports and load limit as
        configured — "local_port" (the real HTTP port when an engine has a
        separate control port, else null) and "start_timeout" (seconds the
        engine may take to load) — so a gateway can route a request to the
        port the model actually answers on and wait long enough for it.
        """
        cfg = self._cfg()
        models = []
        for m, state in zip(cfg["models"], self._pool.map(self._state, cfg["models"])):
            models.append({"id": m["id"], "label": m["label"], "engine": m["engine"], "unit": m["unit"],
                           "gpu": m["gpu"], "port": m["port"], "local_port": m.get("local_port"),
                           "start_timeout": m.get("start_timeout"),
                           "is_chat": bool(m.get("is_chat", True)),
                           "restricted": bool(m.get("restricted", False)), "state": state,
                           "family": m.get("family"), "vision": bool(m.get("vision", False))})
        out = {"machine": cfg["machine"],
               "engines": sorted({m["engine"] for m in cfg["models"]}),
               "models": models, "hold_until": self.hold_until(),
               "boot_default_changes": bool(cfg["boot_default_changes"]),
               "gpus": dict(cfg["gpus"])}
        warnings = []
        if cfg.get("config_error"):
            out["config_error"] = cfg["config_error"]
            warnings.append(f"config error: {cfg['config_error']}; nothing in it is used")
        warnings.extend(cfg.get("config_warnings") or [])
        if warnings:
            out["warnings"] = warnings
        return out

    # -- status
    def status(self) -> dict:
        with self._lock:
            if self._status_cache and time.monotonic() - self._status_cache[0] < 2.0:
                st = dict(self._status_cache[1])
                st["job"] = self.job.to_dict() if self.job else None
                return st
        st = self._compute_status()
        with self._lock:
            self._status_cache = (time.monotonic(), st)
            st = dict(st)
            st["job"] = self.job.to_dict() if self.job else None
        return st

    def _compute_status(self) -> dict:
        cfg = self._cfg()
        models = cfg["models"]
        pool = self._pool
        units = {m["id"]: pool.submit(self.sys.unit_state, m["unit"]) for m in models}
        health = {m["id"]: pool.submit(self.sys.health, m) for m in models}
        cards = cfg["gpus"]
        gpus = {g: pool.submit(self.sys.gpu, bus) for g, bus in cards.items()}
        mem = pool.submit(self.sys.memory)

        items = {}
        for m in models:
            n = m["id"]
            active, enabled = units[n].result()
            ok, detail = health[n].result()
            items[n] = {"unit": m["unit"], "state": self._state(m, active, ok), "label": m["label"], "engine": m["engine"],
                        "is_chat": bool(m.get("is_chat", True)),
                        "restricted": bool(m.get("restricted", False)), "gpu": m["gpu"], "port": m["port"], "active": active,
                        "enabled": enabled, "at_boot": enabled == "enabled", "healthy": ok, "health": detail}

        busy = {}
        futs = {m["id"]: pool.submit(self.sys.chat_busy, m)
                for m in models if m.get("is_chat", True) and items[m["id"]]["active"] == "active"}
        for n, f in futs.items():
            b, d = f.result()
            busy[n] = {"busy": b, "detail": d}

        live = lambda n: items[n]["active"] in ("active", "activating", "deactivating")
        chat_live = [m for m in models if m.get("is_chat", True) and live(m["id"])]
        running = [m["id"] for m in chat_live]
        # The main card: the first of [gpus], or else the first chat model's.
        main_gpu = next(iter(cards), None) or next(
            (m["gpu"] for m in models if m.get("is_chat", True)), DEFAULT_GPU)
        on_main_ids = [m["id"] for m in chat_live if m["gpu"] == main_gpu]
        on_main = "both" if len(on_main_ids) >= 2 else (on_main_ids[0] if on_main_ids else "none")
        ram = mem.result()
        ram_rule = cfg["ram_rule"]

        warnings = []
        for g in dict.fromkeys(m["gpu"] for m in models):  # rule 1: never two chat models on one card
            ids = [m["id"] for m in chat_live if m.get("gpu") == g]
            if len(ids) >= 2:
                warnings.append(f"{ids[0]} and {ids[1]} are both up on the {g} (rule 1). "
                                "One of them will fail out of memory.")
        strata_live = any(m.get("engine") == "strata" and items[m["id"]]["active"] == "active" for m in models)
        images_live = any(not m.get("is_chat", True) and items[m["id"]]["active"] == "active" for m in models)
        if ram_rule and strata_live and images_live:
            warnings.append("Images run next to Strata: RAM is tight (rule 2).")
        for n, b in busy.items():
            if b["busy"]:
                warnings.append(f"{n}: chat in progress ({b['detail']}). Switching cuts it.")
        for m in models:
            if items[m["id"]]["active"] == "failed":
                warnings.append(f"{m['unit']}.service has failed.")
        if isinstance(ram.get("available_mb"), int) and ram["available_mb"] < 2048:
            warnings.append(f"Only {ram['available_mb']} MB RAM available.")
        if cfg.get("config_error"):  # first thing a broken config should say
            warnings.insert(0, f"config error: {cfg['config_error']}; nothing in it is used")
        warnings.extend(cfg.get("config_warnings") or [])

        return {"time": time.time(), "machine": cfg["machine"], "ram_rule": ram_rule,
                "strata_stops_sd_image": cfg["strata_stops_sd_image"],
                "boot_default_changes": bool(cfg["boot_default_changes"]),
                "config_error": cfg.get("config_error"),
                "dry_run": self.sys.dry_run, "mock": self.sys.mock,
                "items": items, "main_gpu": main_gpu, "on_main": on_main,
                "on_4060": on_main,     # its old name, which older clients read
                "gpus": {g: f.result() for g, f in gpus.items()},
                "ram": ram, "busy": busy, "warnings": warnings,
                "hold_until": self.hold_until()}

    # -- actions
    def _no_job_running(self) -> None:
        with self._lock:
            if self.job and self.job.state == "running":
                raise Refused(409, {"error": "job_running", "message": "A switch is already running.",
                                    "job": self.job.to_dict()})

    def _begin(self, kind: str, target: str) -> Job:
        with self._lock:
            if self.job and self.job.state == "running":
                raise Refused(409, {"error": "job_running", "message": "A switch is already running.",
                                    "job": self.job.to_dict()})
            self.job = Job(kind, target)
            self._status_cache = None
            return self.job

    def _run_job(self, job: Job, fn, wait: bool):
        def runner():
            try:
                ok = fn(job)
            except Exception as e:  # report, never leave a job "running"
                job.line(f"error: {e}")
                ok = False
            if ok and job.kind == "switch":
                self._record_switch(job.target, job)  # starts the min_hold_s window,
            job.done(ok)                         # before the job can read "ok"
            with self._lock:
                self._status_cache = None
        if wait:
            runner()
        else:
            threading.Thread(target=runner, name=f"job-{job.id}", daemon=True).start()

    def switch(self, to: str, force: bool = False, keep_default: bool = False, wait: bool = False,
               hold_exempt: bool = False) -> dict:
        cfg = self._cfg()
        target = next((m for m in cfg["models"] if m["id"] == to and m.get("is_chat", True)), None)
        if target is None:
            raise Refused(400, {"error": "bad_request",
                                "message": "to must be a chat model id from the catalogue"})
        if not self.sys.unit_exists(target["unit"]):
            raise Refused(400, {"error": "not_installed",
                                "message": f"{target['id']}: unit {target['unit']}.service is not installed"})
        # A switch in flight wins over everything below: the card is mid-change,
        # so "already running" would be a lie (and the client would chat with a
        # model that is still loading).
        self._no_job_running()
        # Already up? Then there is nothing to switch: no job, no hold, no
        # restart. "starting" = the unit is up but the engine has not
        # answered yet (a load in progress); a client should wait, not re-switch.
        active = self.sys.unit_state(target["unit"])[0]
        healthy, detail = self.sys.health(target) if active in ("active", "reloading") else (False, active)
        state = self._state(target, active, healthy)
        if state in ("active", "starting"):
            return {"kind": "noop", "state": "already_running" if state == "active" else "starting",
                    "model": target["id"], "unit": target["unit"], "detail": detail}
        # boot_default_changes = false makes every switch a keep_default one.
        keep_default = keep_default or not cfg["boot_default_changes"]
        if not hold_exempt:
            refusal = self._hold_refusal()
            if refusal:
                raise Refused(409, refusal)
        others = [m for m in cfg["models"]
                  if m["id"] != to and m.get("is_chat", True) and m.get("gpu") == target.get("gpu")]
        if not force:
            for other in others:
                if self.sys.unit_state(other["unit"])[0] == "active":
                    busy, detail = self.sys.chat_busy(other)
                    if busy:
                        raise Refused(409, {"error": "confirm", "message": "Switch anyway?",
                                            "warnings": [f"{other['id']}: chat in progress ({detail}). "
                                                         "Switching cuts it."]})
        job = self._begin("switch", to)
        self._run_job(job, lambda j: self._do_switch(j, target, others, force, keep_default), wait)
        return job.to_dict()

    def images(self, on: bool, force: bool = False, wait: bool = False) -> dict:
        cfg = self._cfg()
        img = next((m for m in cfg["models"] if not m.get("is_chat", True)), None)
        if img is None:
            raise Refused(400, {"error": "bad_request",
                                "message": "the catalogue has no non-chat (image) model"})
        if not self.sys.unit_exists(img["unit"]):
            raise Refused(400, {"error": "not_installed",
                                "message": f"{img['id']}: unit {img['unit']}.service is not installed"})
        strata_live = any(m.get("engine") == "strata" and self.sys.unit_state(m["unit"])[0] == "active"
                          for m in cfg["models"])
        if on and cfg["ram_rule"] and not force and strata_live:
            raise Refused(409, {"error": "confirm", "message": "Start images anyway?",
                                "warnings": ["Strata is running and leaves about 4 GB of RAM free.",
                                             "Images next to it can push the machine into swap (rule 2)."]})
        job = self._begin("images", "on" if on else "off")
        self._run_job(job, lambda j: self._do_images(j, img, on), wait)
        return job.to_dict()

    def _call(self, job: Job, action: str, unit: str) -> bool:
        job.line(f"systemctl {action} {unit}")
        ok, out = self.sys.systemctl(action, unit)
        if not ok:
            job.line(f"failed: systemctl {action} {unit}: {redact(out)[:300]}")
        return ok

    def _start(self, job: Job, unit: str) -> bool:
        """Start a unit, also one that systemd holds back because it was started too
        often in a while (StartLimitBurst): reset-failed clears that count. Whether
        it could be cleared does not matter; the start says how it went."""
        try:
            ok, out = self.sys.systemctl("reset-failed", unit)
        except OSError as e:
            ok, out = False, str(e)
        why = " ".join(redact(out).split())[:200] or "no reason given"
        job.line(f"systemctl reset-failed {unit}" + ("" if ok else f" failed, ignored: {why}"))
        return self._call(job, "start", unit)

    def _do_switch(self, job: Job, target: dict, others: list, force: bool, keep_default: bool = False) -> bool:
        to, to_unit = target["id"], target["unit"]
        job.line(f"switching the {target.get('gpu')} card to {to}" + (" (forced)" if force else ""))
        if keep_default:
            job.line("mode: keep_default — only start/stop, boot defaults unchanged")
        else:
            job.line("mode: normal — boot defaults change (others disabled, target enabled)")

        for other in others:
            if self.sys.unit_state(other["unit"])[0] == "active":
                busy, detail = self.sys.chat_busy(other)
                if busy:
                    job.line(f"warning: {other['id']} chat in progress ({detail}); it will be cut")
                elif busy is None:
                    job.line(f"note: could not tell if {other['id']} is busy ({detail})")

        if target.get("engine") == "strata" and self.stops_sd_image:
            for img in [m for m in self._cfg()["models"] if not m.get("is_chat", True)]:
                if self.sys.unit_state(img["unit"])[0] in ("active", "activating"):
                    job.line("strata_stops_sd_image: images off first (Strata leaves ~4 GB of RAM free)")
                    if not self._call(job, "stop", img["unit"]):
                        return self._fail(job, img)
                if not keep_default and self.sys.unit_state(img["unit"])[1] == "enabled":
                    if not self._call(job, "disable", img["unit"]):
                        return self._fail(job, img)

        for other in others:
            if self.sys.unit_state(other["unit"])[0] != "inactive":
                if not self._call(job, "stop", other["unit"]):
                    return self._fail(job, other)
            if not keep_default and not self._call(job, "disable", other["unit"]):
                return self._fail(job, other)

        if not self.sys.dry_run:
            # rule 1: never start the target while another one still holds the card
            for other in others:
                if self.sys.unit_state(other["unit"])[0] == "active":
                    job.line(f"{other['unit']} is still active after stop; not starting {to_unit}")
                    return self._fail(job, other)
            if target.get("engine") == "strata" and target.get("local_port"):
                for _ in range(30):
                    if not self.sys.port_open(target["local_port"]):
                        break
                    job.line(f"waiting for port {target['local_port']} to be free")
                    self.sys.sleep(2)
                else:
                    job.line(f"port {target['local_port']} is still taken "
                             "(an engine that was started by hand?)")
                    return self._fail(job, target)

        if not keep_default:
            if not self._call(job, "enable", to_unit):
                return self._fail(job, target)
        if not self._start(job, to_unit):
            return self._fail(job, target)

        if not self._wait_healthy(job, target):
            return self._fail(job, target)
        if target.get("engine") == "strata":
            job.hint = "strata_reload"
            if self.sys.dry_run:
                job.line("[dry-run] would show: reload the Strata chat page before chatting")
            else:
                job.line("Strata is up. Reload the Strata chat page before chatting (MCP tools).")
        return True

    def _do_images(self, job: Job, img: dict, on: bool) -> bool:
        unit = img["unit"]
        if on:
            if not self._call(job, "enable", unit) or not self._start(job, unit):
                return self._fail(job, img)
            if not self._wait_healthy(job, img):
                return self._fail(job, img)
            return True
        if not self._call(job, "stop", unit) or not self._call(job, "disable", unit):
            return self._fail(job, img)
        job.line("images off (stays off after a reboot)")
        return True

    def _wait_healthy(self, job: Job, m: dict) -> bool:
        name, limit = m["id"], m["start_timeout"]
        if self.sys.dry_run:
            job.line(f"[dry-run] would wait up to {limit // 60} min for {probe_url(m)} to answer")
            return True
        job.line(f"waiting for {name} to answer (up to {limit // 60} min)")
        t0 = time.monotonic()
        last_note = t0
        while time.monotonic() - t0 < limit:
            ok, detail = self.sys.health(m)
            if ok:
                job.line(f"{name} healthy after {int(time.monotonic() - t0)} s")
                return True
            active = self.sys.unit_state(m["unit"])[0]
            if active in ("failed", "inactive") and time.monotonic() - t0 > 5:
                job.line(f"{m['unit']}.service is {active}")
                return False
            if time.monotonic() - last_note >= 30:
                job.line(f"still loading ({int(time.monotonic() - t0)} s, {detail})")
                last_note = time.monotonic()
            self.sys.sleep(3)
        job.line(f"{name} not healthy after {limit // 60} min")
        return False

    def _fail(self, job: Job, m: dict) -> bool:
        unit = m["unit"]
        logs = [f"--- journalctl -u {unit} -n 20 ---"] + self.sys.journal_tail(unit, 20)
        if m.get("log_file"):
            logs += [f"--- tail {m['log_file']} ---"] + self.sys.file_tail(m["log_file"], 20)
        job.logs = logs
        job.line("failed; the last log lines are below")
        return False


# --------------------------------------------------------------------------- HTTP

class TokenFile:
    def __init__(self, path: Path):
        self.path = path
        self._cache: tuple[float, str] | None = None

    def get(self) -> str | None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return None
        if not self._cache or self._cache[0] != mtime:
            try:
                self._cache = (mtime, self.path.read_text().strip())
            except OSError:
                return None
        return self._cache[1] or None

    def check(self, header: str) -> bool:
        tok = self.get()
        if not tok or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), tok.encode())


def make_handler(ctl: Controller, token: TokenFile, static_dir: Path = STATIC_DIR):
    page_path = static_dir / "index.html"

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "rig-switch"
        sys_version = ""

        def log_message(self, fmt, *args):  # no headers are logged, so no tokens
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj: dict):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _api_gate(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is not None and origin.lower() not in load_config(ctl.config_path)["allowed_origins"]:
                self._json(403, {"error": "forbidden_origin"})
                return False
            if not token.check(self.headers.get("Authorization", "")):
                self._json(401, {"error": "unauthorized", "message": "missing or wrong key"})
                return False
            return True

        def _body(self) -> dict | None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if n < 0 or n > 1024:
                self._json(400, {"error": "bad_request", "message": "body too large"})
                return None
            try:
                obj = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self._json(400, {"error": "bad_request", "message": "not JSON"})
                return None
            if not isinstance(obj, dict):
                self._json(400, {"error": "bad_request", "message": "expected an object"})
                return None
            return obj

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                try:
                    body = page_path.read_bytes()
                except OSError:
                    return self._json(500, {"error": "page missing"})
                csp = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                       "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                       "frame-ancestors 'none'")
                return self._send(200, body, "text/html; charset=utf-8", {"Content-Security-Policy": csp})
            if path == "/favicon.ico":
                return self._send(204, b"", "text/plain")
            if not path.startswith("/api/"):
                return self._json(404, {"error": "not_found"})
            if not self._api_gate():
                return
            if path == "/api/status":
                return self._json(200, ctl.status())
            if path == "/api/catalog":
                return self._json(200, ctl.catalog())
            if path == "/api/job":
                return self._json(200, {"job": ctl.job.to_dict() if ctl.job else None})
            return self._json(404, {"error": "not_found"})

        do_HEAD = do_GET

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/"):
                return self._json(404, {"error": "not_found"})
            if not self._api_gate():
                return
            body = self._body()
            if body is None:
                return
            force = body.get("force", False)
            if not isinstance(force, bool):
                return self._json(400, {"error": "bad_request", "message": "force must be true or false"})
            keep_default = body.get("keep_default", False)
            if not isinstance(keep_default, bool):
                return self._json(400, {"error": "bad_request", "message": "keep_default must be true or false"})
            try:
                if path == "/api/switch":
                    to = body.get("to")
                    if not isinstance(to, str):
                        return self._json(400, {"error": "bad_request", "message": "to must be a model id"})
                    res = ctl.switch(to, force, keep_default)
                    if res.get("kind") == "noop":  # already running or starting: nothing was done
                        return self._json(200, {k: v for k, v in res.items() if k != "kind"})
                    return self._json(202, {"job": res})
                if path == "/api/images":
                    on = body.get("on")
                    if not isinstance(on, bool):
                        return self._json(400, {"error": "bad_request", "message": "on must be true or false"})
                    return self._json(202, {"job": ctl.images(on, force)})
            except Refused as r:
                return self._json(r.code, r.body)
            return self._json(404, {"error": "not_found"})

        def _refuse(self):
            self._json(405, {"error": "method_not_allowed"})

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="print privileged calls instead of running them")
    ap.add_argument("--mock", action="store_true", help="fake system (tests, trying the page)")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN)
    ap.add_argument("--port", type=int, default=BIND_PORT, help=argparse.SUPPRESS)  # tests only
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--status", action="store_true", help="print status JSON once and exit")
    g.add_argument("--switch", help="run one switch now and exit (a chat model id from the catalogue)")
    g.add_argument("--images", choices=("on", "off"), help="turn images on/off now and exit")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--keep-default", action="store_true",
                    help="with --switch: only start/stop, boot defaults unchanged")
    a = ap.parse_args(argv)
    if a.keep_default and not a.switch:
        ap.error("--keep-default only applies to --switch")

    if unknown := load_config(a.config)["unknown_settings"]:
        print(f"rig-switch: {a.config}: unknown setting: {', '.join(unknown)}. Nothing was started.", file=sys.stderr)
        return 2

    system = MockSystem() if a.mock else System(dry_run=a.dry_run)
    ctl = Controller(system, a.config)

    if a.status:
        print(json.dumps(ctl.status(), indent=2))
        return 0
    if a.switch or a.images:
        try:
            if a.switch:
                # --switch is the owner's override by hand: exempt from the
                # min_hold_s window (it still records the switch time).
                res = ctl.switch(a.switch, a.force, a.keep_default, wait=True, hold_exempt=True)
            else:
                res = ctl.images(a.images == "on", a.force, wait=True)
        except Refused as r:
            print(json.dumps(r.body, indent=2))
            return 2
        if res.get("kind") == "noop":  # already up: nothing was switched
            print(f"{res['model']} is {res['state']} ({res['detail']}); nothing to do")
            return 0
        job = ctl.job.to_dict()
        print("\n".join(job["lines"] + job["logs"]))
        return 0 if job["state"] == "ok" else 1

    if a.port != BIND_PORT and not a.mock:
        ap.error("--port is only for --mock")
    cfg = load_config(a.config)
    bind = cfg["bind"]
    srv = Server((bind, a.port), make_handler(ctl, TokenFile(a.token_file)))
    mode = "mock" if a.mock else ("dry-run" if a.dry_run else "live")
    print(f"rig-switch ({mode}) on http://{bind}:{a.port}/  ram_rule={ctl.ram_rule}  "
          f"strata_stops_sd_image={ctl.stops_sd_image}  boot_default_changes={cfg['boot_default_changes']}",
          flush=True)
    if cfg_error := cfg.get("config_error"):
        print(f"config error: {cfg_error}", flush=True)
    for warning in ctl._cfg().get("config_warnings") or []:
        print(f"config: {warning}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
