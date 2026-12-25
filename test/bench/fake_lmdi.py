#!/usr/bin/env python3
"""A stand-in LMDI-100 for bench tests without real lights.

Run it on a laptop with a 3.3 V USB-to-TTL adapter wired to the lights Pico
(Pico GP4 -> adapter RX, Pico GP5 -> adapter TX, GND -> GND). It answers the
commands the lights bridge sends the way the LMDI-100 manual (No. 25355 rev. 1)
describes, and prints every line in both directions.

    python3 test/bench/fake_lmdi.py /dev/cu.usbserial-XXXX

With no Pico at all, --pty makes a virtual serial port instead, and the lights
bridge opens that as if it were the board's port (docs/lights-bridge.md, "Try
it without an LMDI-100"):

    python3 test/bench/fake_lmdi.py --pty /tmp/lights-sim/ports/Lights_sim

While it runs, type a line to play the room:
    switch 1 70    someone sets load 1 to 70% at the wall (sends S:LOAD 1 70)
    broken 2       load 2 can no longer be read (GETLOAD answers 255)
    online         the LMDI-100 restarts (sends S:ONLINE, forgets STATUS LOAD)
    levels         show every load's level
    quit

Python standard library only. 19200 8N1, no flow control, like the LMDI-100.
"""
import argparse
import os
import re
import select
import sys
import termios
import time
import tty

UNREADABLE = 255


class FakeLmdi:
    def __init__(self, fd, loads):
        self.fd = fd
        self.levels = {n: 0 for n in loads}
        self.subscribed = False
        self.buf = b''

    def say(self, text):
        os.write(self.fd, text.encode('ascii') + b'\r\n')
        print(f'  LMDI -> {text}')

    def load_ids(self, spec):
        ids = []
        for part in spec.split('&'):
            if not part.isdigit():
                return None
            ids.append(int(part))
        return ids

    def changed(self, n, level):
        self.levels[n] = level
        if self.subscribed:
            self.say(f'S:LOAD {n} {level}')

    def command(self, line):
        print(f'Pico -> {line}')
        words = line.split()
        if not words:
            return
        verb = words[0].upper()
        if verb == 'LOAD' and len(words) == 3:
            ids = self.load_ids(words[1])
            if ids is None or not words[2].isdigit() or int(words[2]) > 100:
                self.say(f'R:ERROR {line}')
                return
            self.say(f'R:LOAD {words[1]} {words[2]}')
            for n in ids:
                if n in self.levels and self.levels[n] != UNREADABLE:
                    self.changed(n, int(words[2]))
        elif verb == 'GETLOAD' and len(words) == 2:
            ids = self.load_ids(words[1])
            if ids is None:
                self.say(f'R:ERROR {line}')
                return
            for n in ids:
                self.say(f'R:GETLOAD {n} {self.levels.get(n, UNREADABLE)}')
        elif verb == 'STATUS' and len(words) == 2:
            what = words[1].upper()
            if what in ('LOAD', 'ALL'):
                self.subscribed = True
            elif what == 'NONE':
                self.subscribed = False
            self.say(f'R:STATUS {what}')
        elif verb == 'ECHO':
            self.say('R:ECHO ' + line[5:])
        elif verb == 'VERSION':
            self.say('R:VERSION FAKE-LMDI bench stand-in')
        else:
            self.say(f'R:ERROR {line}')

    def feed(self, data):
        self.buf += data
        parts = re.split(rb'[\r\n\x00]', self.buf)
        self.buf = parts.pop()
        for raw in parts:
            text = raw.decode('ascii', 'replace').strip()
            if text:
                self.command(text)

    def keyboard(self, line):
        words = line.split()
        if not words:
            return True
        if words[0] == 'quit':
            return False
        if words[0] == 'switch' and len(words) == 3 and words[1].isdigit() \
                and words[2].isdigit() and int(words[2]) <= 100 \
                and int(words[1]) in self.levels:
            self.changed(int(words[1]), int(words[2]))
        elif words[0] == 'broken' and len(words) == 2 and words[1].isdigit() \
                and int(words[1]) in self.levels:
            self.levels[int(words[1])] = UNREADABLE
            print(f'  load {words[1]} now answers {UNREADABLE}')
        elif words[0] == 'online':
            self.subscribed = False
            self.say('S:ONLINE')
        elif words[0] == 'levels':
            for n, level in self.levels.items():
                print(f'  load {n}: {level}')
            print(f'  subscribed to STATUS LOAD: {self.subscribed}')
        else:
            print('  ? try: switch <load> <0-100> | broken <load> | online | levels | quit')
        return True


def open_port(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[2] &= ~(termios.PARENB | termios.CSTOPB | termios.CSIZE)
    attrs[2] |= termios.CS8 | termios.CLOCAL | termios.CREAD
    if hasattr(termios, 'CRTSCTS'):
        attrs[2] &= ~termios.CRTSCTS
    attrs[0] &= ~(termios.IXON | termios.IXOFF)
    attrs[4] = attrs[5] = termios.B19200
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def open_pty(link):
    """A virtual serial port, with `link` pointing at the end the bridge opens.

    Returns (our end, the other end). The other end stays open here too, so
    our end does not fail while the bridge is not running.
    """
    if os.path.lexists(link) and not os.path.islink(link):
        raise SystemExit(f'{link} exists and is not a symlink; not replacing it')
    ours, theirs = os.openpty()
    tty.setraw(theirs)
    os.makedirs(os.path.dirname(os.path.abspath(link)), exist_ok=True)
    if os.path.islink(link):
        os.unlink(link)
    os.symlink(os.ttyname(theirs), link)
    return ours, theirs


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument('port', nargs='?', help='the USB serial adapter, e.g. /dev/cu.usbserial-XXXX')
    where.add_argument('--pty', metavar='LINK',
                       help='no hardware: make a virtual serial port and symlink LINK to it')
    ap.add_argument('--loads', default='1,2,3',
                    help='load ids this room has (default 1,2,3)')
    args = ap.parse_args()
    loads = [int(x) for x in args.loads.split(',')]

    theirs = None
    if args.pty:
        fd, theirs = open_pty(args.pty)
    else:
        fd = open_port(args.port)
    lmdi = FakeLmdi(fd, loads)
    print(f'Fake LMDI-100 on {args.pty or args.port}, loads {loads}, 19200 8N1. Type "levels" or "quit".')
    time.sleep(0.2)
    lmdi.say('S:ONLINE')
    typed = b''
    try:
        while True:
            ready, _, _ = select.select([fd, sys.stdin], [], [])
            if fd in ready:
                try:
                    data = os.read(fd, 1024)
                except BlockingIOError:
                    data = b''
                if data:
                    lmdi.feed(data)
            if sys.stdin in ready:
                chunk = os.read(sys.stdin.fileno(), 1024)
                if not chunk:
                    break
                typed += chunk
                *lines, typed = typed.split(b'\n')
                if not all(lmdi.keyboard(x.decode(errors='replace').strip()) for x in lines):
                    break
    except KeyboardInterrupt:
        pass
    finally:
        if args.pty:
            os.unlink(args.pty)
            os.close(theirs)
        os.close(fd)


if __name__ == '__main__':
    main()
