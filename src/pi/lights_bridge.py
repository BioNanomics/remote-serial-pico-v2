"""HomeKit bridge for the Wattstopper LMDI-100 lights, so the Apple Home app
drives them without Node-RED.

One process on the Pi presents itself to the Home app as a bridge with one
dimmable light per DLM load. Switching or dimming a light in the Home app
writes an LMDI-100 command into the board's port under symlinkDir; PtyServer
carries it to the Pico and the Pico to the LMDI-100 over RS-232.

Unlike the blinds' MNI card, the LMDI-100 talks back (Wattstopper "LMDI-100
Interface Host Commands", No. 25355 rev. 1):

    LOAD <load> <level>\r     set a load, level 0-100 (0 = off); Raj's flow
                              sent exactly this, with 100 for on
    GETLOAD 1&2&3\r           ask for levels; one  R:GETLOAD <load> <level>
                              per load, 255 when the load cannot be read
    STATUS LOAD\r             subscribe: from then on  S:LOAD <load> <level>
                              whenever a level changes, a wall switch too
    S:ONLINE                  sent by the LMDI-100 when it powers up

So the bridge keeps the port open and reads it: it subscribes to load status,
asks for every level when it connects (and every LightsPollSeconds, in case a
status message is lost), and shows in the Home app the level the LMDI-100
reports, not just the one last sent. "R:LOAD" is only an acknowledgement
(the manual says so), so it is not taken as the level.

Configuration lives in config.yaml (flat `key: value`, read by rsp_config):

    LightsBoard: Lights_pico            # board name or serial under symlinkDir
    Light.Kitchen: 1                    # one line per light: Home app name: DLM load (1-64)
    LightsBridgePort: 51827             # optional
    LightsBridgeState: '<root>/data/lights-bridge.state'   # optional
    LightsPollSeconds: 300              # optional, 0: only ask when connecting

Run:  python lights_bridge.py --config <root>/config.yaml
The first start prints the setup code to type into the Home app.
"""
import asyncio
import logging
import os
import re
import select
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rsp_config  # noqa: E402

log = logging.getLogger('lights_bridge')

# Gap between two commands on the serial line.
COMMAND_GAP_S = 0.1

# Dragging a light's slider sends a stream of levels; the same level to the
# same light within this window is sent once.
REPEAT_WINDOW_S = 1.0

# How long to wait before opening the port again after it went away.
REOPEN_S = 2.0

# HomeKit accessory id of load N is AID_BASE + N (ids 1 and 7 are reserved).
AID_BASE = 100

# The level the LMDI-100 reports for a load it cannot read.
UNKNOWN_LEVEL = 255

# R:GETLOAD 3 100  /  S:LOAD 3 100  (the manual shows "R: " with a space too)
LEVEL_LINE = re.compile(r'^(?:R:\s*GETLOAD|S:\s*LOAD)\s+(\d+)\s+(\d+)\s*$', re.IGNORECASE)
ONLINE_LINE = re.compile(r'^S:\s*ONLINE\s*$', re.IGNORECASE)


def load_number(value):
    """Normalize a DLM load id (1-64)."""
    text = str(value).strip()
    if not text.isdigit() or not 1 <= int(text) <= 64:
        raise ValueError(f'load must be 1-64, got {value!r}')
    return int(text)


def level_value(value):
    level = int(value)
    if not 0 <= level <= 100:
        raise ValueError(f'level must be 0-100, got {value!r}')
    return level


def set_command(load, level):
    """The LMDI-100 command that sets one load to a level (0 = off)."""
    return f'LOAD {load_number(load)} {level_value(level)}\r'.encode('ascii')


def get_command(loads):
    """The LMDI-100 command that asks for the level of every load listed."""
    return f'GETLOAD {"&".join(str(load_number(n)) for n in loads)}\r'.encode('ascii')


SUBSCRIBE = b'STATUS LOAD\r'


def parse_line(line):
    """What one line from the LMDI-100 says.

    ('level', load, level) for a GETLOAD answer or a load status message,
    ('online',) when the LMDI-100 has just powered up, None for anything else.
    """
    text = line.strip()
    m = LEVEL_LINE.match(text)
    if m:
        return ('level', int(m.group(1)), int(m.group(2)))
    if ONLINE_LINE.match(text):
        return ('online',)
    return None


def bridge_settings(cfg):
    """Pull the bridge's settings out of a parsed config.yaml.

    Raises ValueError with a message meant for the person editing the file.
    """
    board = cfg.get('LightsBoard')
    if not board:
        raise ValueError('config.yaml has no LightsBoard: (the board name or serial the lights hang off)')
    symlink_dir = cfg.get('symlinkDir')
    if not symlink_dir:
        raise ValueError('config.yaml has no symlinkDir: (where PtyServer puts the boards\' ports)')
    lights = []
    seen = set()
    for key, value in cfg.items():
        if not key.startswith('Light.'):
            continue
        name = key[len('Light.'):].strip()
        if not name:
            raise ValueError(f'{key}: needs a name after "Light."')
        try:
            load = load_number(value)
        except ValueError as e:
            raise ValueError(f'{key}: {e}') from None
        if load in seen:
            raise ValueError(f'{key}: load {load} is listed twice')
        seen.add(load)
        lights.append((name, load))
    if not lights:
        raise ValueError('config.yaml lists no lights: add lines like  Light.Kitchen: 1')
    state_file = cfg.get('LightsBridgeState')
    if not state_file:
        if not cfg.get('StateFile'):
            raise ValueError('config.yaml has neither LightsBridgeState: nor StateFile: to place the bridge\'s state next to')
        state_file = os.path.join(os.path.dirname(str(cfg['StateFile'])), 'lights-bridge.state')
    return {
        'port': os.path.join(str(symlink_dir), str(board)),
        'lights': lights,
        'hap_port': int(cfg.get('LightsBridgePort', 51827)),
        'state_file': str(state_file),
        'poll_s': max(0, int(cfg.get('LightsPollSeconds', 300))),
    }


class LmdiLine:
    """The board's port, held open both ways.

    send() writes one command, spaced from the last. run() reads what the
    LMDI-100 sends and hands each line to on_line; it opens the port again
    whenever it goes away or the symlink moves to a new pty (PtyServer
    restarted), and calls on_connect after every open.
    """

    def __init__(self, path, on_line=lambda line: None, on_connect=lambda: None,
                 gap_s=COMMAND_GAP_S, reopen_s=REOPEN_S, opener=None):
        self.path = path
        self.on_line = on_line
        self.on_connect = on_connect
        self.gap_s = gap_s
        self.reopen_s = reopen_s
        self.opener = opener or (lambda p: os.open(p, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK))
        self.lock = threading.RLock()
        self.fd = None
        self.target = None
        self.last = 0.0

    def _open(self):
        with self.lock:
            if self.fd is None:
                self.target = os.path.realpath(self.path)
                self.fd = self.opener(self.path)   # OSError when the board is not connected
            return self.fd

    def close(self):
        with self.lock:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None

    def send(self, data):
        with self.lock:
            wait = self.last + self.gap_s - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            fd = self._open()
            try:
                os.write(fd, data)
            except OSError:
                self.close()
                raise
            self.last = time.monotonic()

    def _moved(self):
        return os.path.realpath(self.path) != self.target

    def run(self, stop, poll_s=1.0):
        buf = b''
        while not stop.is_set():
            if self.fd is None:
                try:
                    self._open()
                    buf = b''
                    self.on_connect()
                except OSError as e:
                    log.debug('port %s not ready: %s', self.path, e)
                    self.close()
                    stop.wait(self.reopen_s)
                    continue
            fd = self.fd
            try:
                ready = select.select([fd], [], [], poll_s)[0]
                data = os.read(fd, 4096) if ready else None
            except (OSError, ValueError, TypeError) as e:
                # EIO once PtyServer closes the other end; ValueError/TypeError
                # if send() closed the fd under us.
                log.info('port %s went away (%s); opening it again', self.path, e)
                self.close()
                stop.wait(self.reopen_s)
                continue
            if data is None:
                if self._moved():
                    log.info('port %s now points to a new pty; opening it again', self.path)
                    self.close()
                continue
            if data == b'':
                self.close()
                stop.wait(self.reopen_s)
                continue
            buf += data
            *lines, buf = re.split(rb'[\r\n\x00]', buf)
            for raw in lines:
                if raw.strip():
                    self.on_line(raw.decode('ascii', 'replace'))
            if len(buf) > 4096:   # no line end in sight: not the LMDI-100 talking
                buf = b''


def build_driver(settings, line):
    """Make the HAP-python driver with one bridge and a light per load."""
    from pyhap.accessory import Accessory, Bridge
    from pyhap.accessory_driver import AccessoryDriver
    from pyhap.const import CATEGORY_LIGHTBULB, HAP_SERVER_STATUS
    from pyhap.delegates import ServiceDelegate
    from pyhap.errors import HapStatusError

    class Writes(ServiceDelegate):
        """The Home app's On and Brightness writes for one light, together."""

        def __init__(self, light):
            self.light = light

        async def on_set(self, values, context):
            by_name = {char.display_name: value for char, value in values.items()}
            level = self.light.level_for(by_name)
            if level is None:
                return
            try:
                await asyncio.get_running_loop().run_in_executor(None, self.light.send, level)
            except OSError as e:
                log.error('light %s (load %d): could not reach the board at %s: %s',
                          self.light.display_name, self.light.load, line.path, e)
                # The write is undone, and the Home app shows the light as not responding.
                raise HapStatusError(HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE) from e
            asyncio.get_running_loop().call_soon(self.light.show, level)

    class Light(Accessory):
        category = CATEGORY_LIGHTBULB

        def __init__(self, driver, name, load):
            # The accessory id follows the load, so the Home app keeps each
            # light's room and settings when the list in config.yaml changes.
            super().__init__(driver, name, aid=AID_BASE + load)
            self.load = load
            self.dim = 100            # the level On goes back to
            self.last_sent = (None, 0.0)
            self.set_info_service(manufacturer='Wattstopper (DLM)', model='LMDI-100 load',
                                  serial_number=f'load-{load}')
            svc = self.add_preload_service('Lightbulb', chars=['Brightness'])
            self.on = svc.configure_char('On')
            self.brightness = svc.configure_char('Brightness')
            self.on.set_value(False, should_notify=False)
            self.brightness.set_value(100, should_notify=False)
            svc.delegate = Writes(self)

        def level_for(self, values):
            """The level to send for one Home app write (None: nothing to send)."""
            if values.get('On') is False:
                return 0
            if 'Brightness' in values:
                return level_value(values['Brightness'])
            if values.get('On') is True:
                return self.dim
            return None

        def send(self, level):
            last_level, last_time = self.last_sent
            if level == last_level and time.monotonic() - last_time < REPEAT_WINDOW_S:
                return
            line.send(set_command(self.load, level))
            self.last_sent = (level, time.monotonic())
            log.info('light %s (load %d) -> %d', self.display_name, self.load, level)

        def show(self, level):
            """Show a level in the Home app: off keeps the brightness to come back to."""
            if level > 0:
                self.dim = level
                if self.brightness.get_value() != level:
                    self.brightness.set_value(level)
            if self.on.get_value() != (level > 0):
                self.on.set_value(level > 0)

    driver = AccessoryDriver(port=settings['hap_port'], persist_file=settings['state_file'])
    bridge = Bridge(driver, 'Lights')
    bridge.set_info_service(manufacturer='remote-serial-pico', model='Lights bridge')
    lights = []
    for name, load in settings['lights']:
        light = Light(driver, name, load)
        bridge.add_accessory(light)
        lights.append(light)
    driver.add_accessory(bridge)
    return driver, lights


class Feedback:
    """Turns what the LMDI-100 says into what the Home app shows."""

    def __init__(self, settings, line, lights, call=lambda fn, *a: fn(*a)):
        self.loads = [load for _, load in settings['lights']]
        self.line = line
        self.by_load = {light.load: light for light in lights}
        self.call = call   # runs fn(*args) on the HomeKit event loop

    def ask(self):
        """Subscribe to load status and ask for every level."""
        try:
            self.line.send(SUBSCRIBE)
            self.line.send(get_command(self.loads))
        except OSError as e:
            log.warning('could not ask the lights for their levels: %s', e)

    def on_line(self, text):
        said = parse_line(text)
        if said is None:
            log.debug('from the LMDI-100: %r', text)
            return
        if said[0] == 'online':
            log.info('the LMDI-100 has restarted; subscribing again')
            threading.Thread(target=self.ask, daemon=True).start()
            return
        _, load, level = said
        light = self.by_load.get(load)
        if light is None:
            return
        if level == UNKNOWN_LEVEL:
            log.warning('light %s (load %d): the LMDI-100 cannot read its level', light.display_name, load)
            return
        if level > 100:
            log.warning('light %s (load %d): level %d out of range, ignored', light.display_name, load, level)
            return
        self.call(light.show, level)


def poll_loop(feedback, period_s, stop):
    while period_s and not stop.wait(period_s):
        try:
            feedback.line.send(get_command(feedback.loads))
        except OSError as e:
            log.warning('level poll skipped: %s', e)


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')
    config_path, _ = rsp_config.split_config_arg(list(sys.argv[1:] if argv is None else argv))
    try:
        settings = bridge_settings(rsp_config.load(config_path))
    except (OSError, ValueError) as e:
        log.error('%s', e)
        return 2
    line = LmdiLine(settings['port'])
    driver, lights = build_driver(settings, line)
    feedback = Feedback(settings, line, lights,
                        call=lambda fn, *a: driver.loop.call_soon_threadsafe(fn, *a))
    line.on_line = feedback.on_line
    line.on_connect = lambda: threading.Thread(target=feedback.ask, daemon=True).start()
    log.info('bridge for %d light(s) on %s, HomeKit port %d', len(settings['lights']),
             settings['port'], settings['hap_port'])
    if not driver.state.paired:
        log.info('not paired yet: in the Home app, Add Accessory -> More options -> Lights, '
                 'setup code %s', driver.state.pincode.decode())
    stop = threading.Event()
    threading.Thread(target=line.run, args=(stop,), daemon=True).start()
    threading.Thread(target=poll_loop, args=(feedback, settings['poll_s'], stop), daemon=True).start()
    signal.signal(signal.SIGTERM, driver.signal_handler)
    driver.start()
    stop.set()
    line.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
