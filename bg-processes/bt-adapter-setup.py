#!/usr/bin/env python3
"""Select the Bluetooth adapter and make it broadcast hi-fi-connect.

bt-agent.service runs this script before the pairing agent starts.
1. Wait for a USB adapter. At boot it can appear some seconds after the service.
2. If there is no USB adapter after USB_WAIT seconds, use the onboard chip.
3. Set the alias. BlueZ replaces "Name" in main.conf with the hostname of the Pi,
   but an alias has priority over the hostname. BlueZ stores the alias.
4. Turn the other adapters off, so a phone can find only one hi-fi-connect.
5. Unblock all devices. A power cut during a reconnect by bt-a2dp-fix.py can leave
   a phone blocked, and BlueZ stores that.
6. Trust all paired devices. Then a phone that connects before the pairing agent
   starts is not refused.
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

NAME = "hi-fi-connect"
USB_WAIT = 30    # seconds to wait for a USB adapter
READY_WAIT = 20  # seconds to wait until BlueZ has the adapter
SYSFS = Path("/sys/class/bluetooth")


def log(text):
    print(text, flush=True)


def adapters():
    """Return {name: True for a USB adapter}, for example {"hci0": True}."""
    found = {}
    for p in sorted(SYSFS.glob("hci*")):
        if re.fullmatch(r"hci\d+", p.name):  # not hci0:64, which is a connection
            found[p.name] = "/usb" in str(p.resolve())
    return found


def choose():
    end = time.monotonic() + USB_WAIT
    while True:
        found = adapters()
        usb = [n for n, is_usb in found.items() if is_usb]
        if usb:
            return usb[0], found
        if time.monotonic() >= end:
            return next(iter(found), None), found
        time.sleep(1)


def busctl(*args):
    return subprocess.run(["busctl", "--system", *args],
                          capture_output=True, text=True, timeout=30)


def put(name, prop, kind, value, iface="org.bluez.Adapter1"):
    """Set a property of an adapter ("hci0") or a device ("hci0/dev_...")."""
    r = busctl("set-property", "org.bluez", f"/org/bluez/{name}",
               iface, prop, kind, value)
    if r.returncode:
        log(f"{name}: cannot set {prop}: {r.stderr.strip()}")
    return r.returncode == 0


def wait_ready(hci):
    end = time.monotonic() + READY_WAIT
    while time.monotonic() < end:
        r = busctl("get-property", "org.bluez", f"/org/bluez/{hci}",
                   "org.bluez.Adapter1", "Address")
        if r.returncode == 0:
            return True
        time.sleep(1)
    return False


def repair_devices(hci):
    r = busctl("--json=short", "call", "org.bluez", "/",
               "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
    if r.returncode:
        log(f"cannot read the device list: {r.stderr.strip()}")
        return
    device = "org.bluez.Device1"
    for path, ifaces in json.loads(r.stdout)["data"][0].items():
        if device not in ifaces or not path.startswith(f"/org/bluez/{hci}/"):
            continue
        name = path.removeprefix("/org/bluez/")
        is_set = {k: v["data"] for k, v in ifaces[device].items()}
        if is_set.get("Blocked") and put(name, "Blocked", "b", "false", device):
            log(f"{name}: unblocked")
        if is_set.get("Paired") and not is_set.get("Trusted") \
                and put(name, "Trusted", "b", "true", device):
            log(f"{name}: trusted")


def main():
    hci, found = choose()
    if hci is None:
        log("no Bluetooth adapter found")
        return 1
    log(f"use {hci} ({'USB' if found[hci] else 'onboard'})")
    # BlueZ does not start at boot while the kernel has no Bluetooth adapter
    subprocess.run(["systemctl", "start", "bluetooth.service"], timeout=60)
    if not wait_ready(hci):
        log(f"{hci}: BlueZ does not have this adapter. Look at: dmesg | grep -i bluetooth")
        return 1
    for other in found:
        if other != hci and wait_ready(other):
            put(other, "Powered", "b", "false")
    repair_devices(hci)
    ok = all([
        put(hci, "Alias", "s", NAME),
        put(hci, "Powered", "b", "true"),
        put(hci, "DiscoverableTimeout", "u", "0"),
        put(hci, "PairableTimeout", "u", "0"),
        put(hci, "Discoverable", "b", "true"),
        put(hci, "Pairable", "b", "true"),
    ])
    if ok:
        log(f"{hci}: broadcasts {NAME}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
