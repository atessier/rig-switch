# Installing rig-switch as a service

By hand, on the machine that runs the models. The examples have two chat units, `qwen` and
`strata`; put yours in their place, and your user name for `YOUR_USER`.

## 1. The files

```bash
sudo mkdir -p /opt/rig-switch
sudo cp -r rig_switch.py static /opt/rig-switch/
sudo install -m 0644 examples/two-cards.toml /opt/rig-switch/rig-switch.toml
sudoedit /opt/rig-switch/rig-switch.toml        # your models and cards
nvidia-smi --query-gpu=pci.bus_id,name --format=csv,noheader    # the PCI buses for [gpus]
```

## 2. The key

```bash
openssl rand -hex 32 | sudo install -m 0600 -o YOUR_USER /dev/stdin /opt/rig-switch/token
```

It is what the page asks for, and what a client sends as `Authorization: Bearer <key>`.

## 3. sudoers

rig-switch runs `sudo -n /usr/bin/systemctl <action> <unit>` and nothing else. Allow exactly that,
in `sudo visudo -f /etc/sudoers.d/rig-switch`:

```
YOUR_USER ALL=(root) NOPASSWD: \
    /usr/bin/systemctl start qwen, /usr/bin/systemctl stop qwen, \
    /usr/bin/systemctl enable qwen, /usr/bin/systemctl disable qwen, \
    /usr/bin/systemctl reset-failed qwen, \
    /usr/bin/systemctl start strata, /usr/bin/systemctl stop strata, \
    /usr/bin/systemctl enable strata, /usr/bin/systemctl disable strata, \
    /usr/bin/systemctl reset-failed strata
```

- Write each unit as in the config: to sudo, `qwen` and `qwen.service` are not the same.
- With `boot_default_changes = false`, leave the `enable` and `disable` entries out.
- Image servers need the same entries. `/api/images` always uses `enable` and `disable`.

## 4. The service

```bash
sed "s/YOUR_USER/$USER/" deploy/rig-switch.service | sudo tee /etc/systemd/system/rig-switch.service
sudo systemctl daemon-reload
sudo systemctl enable --now rig-switch
journalctl -u rig-switch -n 20 --no-pager
```

The log names anything in the config that it could not use. With a setting that it does not know, it does
not start, and the log says which one.

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8093/api/catalog     # 401: it wants the key
curl -s -H "Authorization: Bearer $(cat /opt/rig-switch/token)" http://127.0.0.1:8093/api/catalog
```

## 5. From another machine

Either put a proxy in front, or set `bind = "0.0.0.0"` and let the firewall say who may ask.
For one other machine, a gateway at 192.0.2.10 say:

```bash
sudo ufw allow from 192.0.2.10 to any port 8093 proto tcp
```

`bind` is read at start: restart the service after a change. To use the page there, put the
address you open it at in `allowed_origins`; without it the page shows the status, and a switch
is refused with 403.

## Undo

```bash
sudo systemctl disable --now rig-switch
sudo rm -r /opt/rig-switch /etc/systemd/system/rig-switch.service /etc/sudoers.d/rig-switch
sudo systemctl daemon-reload
```
