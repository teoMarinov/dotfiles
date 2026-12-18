#!/usr/bin/env python3
"""Toggle: repeatedly press 2, 2, 4 (random 0.09–0.21 s apart) until run again.

Bound to SUPER + F1 in keybinds.lua. Uses ydotool (needs ydotoold running:
`systemctl --user enable --now ydotool`). Not wtype: it uploads a fresh keymap
per call, and apps that ignore it (games/XWayland) read keycode 9 as Escape.
"""
import os
import random
import signal
import subprocess
import sys
import time

PIDFILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "keysequence.pid")
# Linux evdev keycodes (input-event-codes.h): KEY_2 = 3, KEY_4 = 5
KEYS = [3, 3, 5]
DELAY_MIN, DELAY_MAX = 0.09, 0.21  # random delay between key presses (s)


def notify(msg):
    subprocess.run(["notify-send", "-t", "1500", "Key sequence", msg], check=False)


def running_pid():
    try:
        with open(PIDFILE) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)  # raises if not alive
        return pid
    except (OSError, ValueError):
        return None


def main():
    pid = running_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        notify("OFF")
        return

    with open(PIDFILE, "w") as f:
        f.write(str(os.getpid()))

    def stop(*_):
        try:
            os.remove(PIDFILE)
        except OSError:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    notify("ON")
    time.sleep(0.3)  # let SUPER/F1 be released so they don't combine with the keys

    try:
        while True:
            for key in KEYS:
                subprocess.run(["ydotool", "key", f"{key}:1", f"{key}:0"], check=False)
                time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))
    finally:
        stop()


if __name__ == "__main__":
    main()
