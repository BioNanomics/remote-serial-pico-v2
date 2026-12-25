# Home app bridge for the lights

The Pi can show the Wattstopper DLM lights in the Apple Home app, with no
Node-RED in between. `src/pi/lights_bridge.py` presents itself to the Home app
as a bridge named **Lights** with one dimmable light per DLM load. Switching or
dimming a light in the Home app becomes an LMDI-100 command written into the
lights board's port, and PtyServer and the Pico carry it to the LMDI-100:

```
iPhone Home app ──WiFi──> lights bridge (Pi) ──> <root>/ports/<board> ──> PtyServer ──TLS──> Pico ──RS232──> LMDI-100 ──DLM──> loads
```

It works like the [blinds bridge](homekit-bridge.md) and can run next to it on
the same Pi: each is its own service, with its own pairing and HomeKit port.
The difference is that the LMDI-100 answers, so the Home app shows the level
each light is really at, including after someone uses a wall switch.

## Turn it on

List the board and the loads in `<root>/config.yaml`, then run the installer:

```yaml
LightsBoard: Lights_pico        # the board's name in the serial map, or its serial
Light.Kitchen: 1                # one line per light: Home app name: DLM load id (1-64)
Light.Kitchen Island: 2
Light.Living: 3
```

```bash
sudo remote-serial-pico install
sudo remote-serial-pico doctor      # "lights bridge library" and "lights bridge running" OK
```

`install` installs the HomeKit library (HAP-python, pinned; shared with the
blinds bridge), writes `/etc/systemd/system/lights-bridge.service`, and starts
it. Taking `LightsBoard` out of `config.yaml` and running `install` again stops
and removes the service; the blinds bridge is not affected.

Optional settings: `LightsBridgePort` (default 51827; the blinds bridge uses
51826) and `LightsPollSeconds` (how often the bridge asks the LMDI-100 for
every level in case a status message was missed, default 300; 0 asks only when
the port connects).

The load ids are the ones assigned in the DLM room (see the DLM System Guide).
Raj's Node-RED flow used 1 Kitchen, 2 Kitchen Island and 3 Living; check them
against the room before relying on them.

## Pair it with the Home app

As for the blinds, pair it straight after installing:

1. Find the setup code:
   ```bash
   sudo journalctl -u lights-bridge.service | grep "setup code"
   ```
2. On an iPhone on the same WiFi: **Home** → **+** → **Add Accessory** →
   **More options…** → **Lights** → **Add Anyway** → enter the setup code.

The Home app knows each light by its **load id**, so reordering or renaming
lines keeps its room and settings; changing a load id makes it a new light.
After editing the `Light.` lines: `sudo systemctl restart lights-bridge.service`.

## What the bridge sends and reads

| | Line | When |
|---|---|---|
| sends | `LOAD <load> <level>\r` | a light switched or dimmed in the Home app (0 = off). On goes back to the light's last brightness, 100 the first time |
| sends | `STATUS LOAD\r` | every time the port opens, and after `S:ONLINE`: subscribe to level changes |
| sends | `GETLOAD 1&2&3\r` | the same times, and every `LightsPollSeconds` |
| reads | `R:GETLOAD <load> <level>` | the answer to GETLOAD, one line per load |
| reads | `S:LOAD <load> <level>` | a level changed, from anywhere (wall switch, scene, the Home app) |
| reads | `S:ONLINE` | the LMDI-100 powered up and forgot the subscription |

`R:LOAD …` is only an acknowledgement (the manual says so), so it is not taken
as a level; the Home app shows what `GETLOAD` and `S:LOAD` report. A level of
255 means the LMDI-100 cannot read that load: the bridge logs it and leaves the
light as it was.

The bridge holds the port open to read these, and opens it again when PtyServer
restarts (the port then points to a new pty) or the board comes back. Nothing
else should read the lights port while the bridge runs: two readers would each
see only part of what the LMDI-100 sends.

The commands come from Raj's Node-RED flow (`LOAD n 100` / `LOAD n 0`, and
`GETLOAD 1&2&3` for status) and from the Wattstopper manual, *LMDI-100 Interface
Host Commands* (No. 25355, rev. 1): 19200 bps 8N1, commands end in CR, answers
in CR LF.

## Troubleshooting

| What you see | What it means |
|---|---|
| **Lights** does not appear under More options | The iPhone is not on the Pi's network, or the bridge is not running: `systemctl status lights-bridge.service` |
| A light shows **No Response** after a change | The bridge could not write to the board's port: the Pico is not connected. `remote-serial-pico status`, then `sudo journalctl -u lights-bridge.service -n 30` |
| Lights work from the Home app but never show wall-switch changes | `STATUS LOAD` is not getting through or the LMDI-100 is not answering: `grep -i "load" <root>/data/ptyserver.log` shows what went each way. The poll still corrects the Home app every `LightsPollSeconds` |
| "the LMDI-100 cannot read its level" in the journal | The LMDI-100 answered 255 for that load: a DLM wiring or load-id problem, not the bridge |
| Need to pair again | Remove **Lights** from the Home app, then `sudo systemctl stop lights-bridge.service`, delete `lights-bridge.state` in the data directory, start it again and pair with the new setup code |

## Try it without an LMDI-100

`test/bench/fake_lmdi.py` answers the way the manual says an LMDI-100 does. With
`--pty` it needs no hardware: it makes a virtual serial port, and the bridge
opens that as the board's port. Everything runs on one computer (macOS or
Linux) on the same WiFi as the iPhone. It tests the Home app and the bridge,
not PtyServer, the Pico, the wiring or the DLM network.

```bash
mkdir -p /tmp/lights-sim
python3 -m venv /tmp/lights-sim/venv
/tmp/lights-sim/venv/bin/pip install HAP-python==6.0.1
cat > /tmp/lights-sim/config.yaml <<'EOF'
symlinkDir: /tmp/lights-sim/ports
LightsBoard: Lights_sim
LightsBridgeState: /tmp/lights-sim/lights-bridge.state
Light.Kitchen: 1
Light.Kitchen Island: 2
Light.Living: 3
EOF
```

Then, from the repo, in two terminals:

```bash
python3 test/bench/fake_lmdi.py --pty /tmp/lights-sim/ports/Lights_sim
```

```bash
/tmp/lights-sim/venv/bin/python src/pi/lights_bridge.py --config /tmp/lights-sim/config.yaml
```

Pair with the setup code the bridge prints. The first terminal shows every
command that arrives. Type `switch 1 70` there to play someone using a wall
switch, or `online` for an LMDI-100 that restarted. Remove **Lights** from the
Home app when done. If macOS asks whether Python may accept incoming
connections, allow it, or the iPhone cannot reach the bridge.

## Not yet tested on hardware

The bridge is tested against a simulated LMDI-100 (above), with the replies the
manual documents. Still to check on the bench with the real
LMDI-100: the reply format (the manual shows both `R:GETLOAD` and `R: GETLOAD`),
that `STATUS LOAD` produces `S:LOAD` lines for wall-switch changes, and the load
ids of the office room.

## Security

The same as the blinds bridge: the pairing file (`lights-bridge.state`) holds
the bridge's private key and is written 0600 as the service user (`doctor`
checks); HomeKit encrypts its own traffic on TCP 51827; the service runs as the
service user with a read-only file system except the data directory.
