# rig-switch

A small service for a machine that runs local models. It shows what runs on each graphics card
and switches between the models that share one, from a web page or over an API. Each model is a
systemd unit you already have; rig-switch starts and stops them, one per card at a time.

Python's standard library only: one file and one page.

<img src="docs/page.png" width="360" alt="The page: two cards, what runs on each, a button to switch">

It works alone. With [rig-gateway](https://github.com/atessier/rig-gateway) in front, the models of
several machines are behind one OpenAI-compatible API, and a chat starts the model it needs;
[aiui](https://github.com/atessier/aiui) is a chat app that uses both.

## Try it

Needs Python 3.11 or newer. Nothing real is touched:

```bash
git clone https://github.com/atessier/rig-switch.git
cd rig-switch
echo try-me > /tmp/rig-switch-token
python3 rig_switch.py --mock --token-file /tmp/rig-switch-token
```

Open http://localhost:8093 and give `try-me` as the key.

## Use it

You need Linux with systemd, a unit for each model, and for the readings of a card `nvidia-smi`.

1. Copy `examples/two-cards.toml` to `~/.config/rig-ui/rig-switch.toml` and put your models in.
2. Look at what it sees, and at what a switch would run, without running it:

   ```bash
   python3 rig_switch.py --dry-run --status
   python3 rig_switch.py --dry-run --switch qwen
   ```
3. Install it as a service: [deploy/INSTALL.md](deploy/INSTALL.md), with the sudoers rule, the key
   and the firewall.

All options are described at the top of `rig_switch.py`.

## The API

Every call needs `Authorization: Bearer <key>`.

| Call | What it does |
|---|---|
| `GET /api/catalog` | the machine, its cards, its models and the state of each |
| `GET /api/status` | the same for people: health, memory, temperatures, warnings, the last job |
| `POST /api/switch` `{"to": "qwen"}` | switches; also `"force": true` (cut a chat in progress) and `"keep_default": true` (leave what starts at boot alone) |
| `POST /api/images` `{"on": true}` | starts or stops the first model that is not a chat model |
| `GET /api/job` | the switch in progress, or the last one |

A 409 says why not: `confirm` (a chat is in progress; `force` goes on), `hold` (the last switch was
too recent, see `min_hold_s`) or `job_running`.

## Safety

- It listens on 127.0.0.1 unless the config says otherwise. It speaks plain HTTP: put a VPN or a
  TLS proxy in between when the network is not yours.
- Whoever has the key can start and stop the units of the config, and nothing else. Only
  those unit names reach `systemctl`, and sudoers should allow no more than them.
- A browser is refused on any address but localhost, until it is in `allowed_origins`.
- Keys are read from files when they are needed, and never logged.

## The states of a model

`GET /api/catalog` gives every model a `state`, and `GET /api/status` gives every item the same
one. rig-gateway and aiui go by these words, so do not rename one here alone.

| State | How it is decided | What a client does |
|---|---|---|
| `active` | the unit is active **and** the engine answers | uses it; no switch |
| `starting` | the unit is active and the engine does not answer (yet), or the unit is still activating | waits; `POST /api/switch` starts nothing and answers `starting` too |
| `inactive` | the unit is stopped, stopping or failed | may switch to it |
| `missing` | the unit is not installed: a stale entry in the config | shows it; a switch is refused (400) |
| `unknown` | systemctl gave no answer | does not take it for running |

rig-gateway serves a model at once only when it is `active`. For any other word it asks for a
switch, if the key may switch, and waits when the answer is `starting`; a key that may not
switch gets "not running".

**The engine answers** when its health check gives 200, or 401 or 403: then something is up and
wants a key that rig-switch does not have. Refused, timed out, 503 (loading) and the rest are no
answer. The check goes to

- `http://127.0.0.1:<local_port>` with the path of `health_url`, when the entry has a
  `local_port`: the engine's own port. `port` and `health_url` may then be a door in front of it
  (Caddy) that wants a key, and that answers whether the engine is up or not;
- `health_url` otherwise.

An engine that answers is not enough by itself, because models share a port: the unit says which
of them it is.

`POST /api/switch` has words of its own: `already_running` (the model is `active`) and `starting`,
both with 200 and nothing done, or 202 with a job, whose `state` is `running`, `ok` or `failed`.
In `/api/status`, `active` is systemd's own word for the unit and `healthy` whether the engine
answers.

## Starting a unit

Before a start, rig-switch runs `sudo -n systemctl reset-failed <unit>`: systemd refuses a unit
that was started too often in a while (`StartLimitBurst`) until then. It needs a sudoers line for
each unit, next to those for start and stop, with the unit written as in the config. If it fails,
the job says so in one line and the start goes on.

## Tests

`python3 -m unittest discover -s tests`. Fakes only: no real unit, engine or key.

## Licence

[MIT](LICENSE).
