#!/bin/bash
# An iPhone does not tell the Pi when you move the playhead. BlueZ 5.82 does not ask
# for the position during a song, so the page stays wrong until the next pause.
#
# This script builds BlueZ 5.82 with bluez-position.patch, which asks for the position
# once a second. The bluez package does not change: a systemd drop-in selects the new
# program. Pairings stay.
#
#   bash install-bluez-position.sh            install
#   bash install-bluez-position.sh --remove   use the original program again
set -euo pipefail

VERSION=5.82
COMMIT=0efa20cbf3fb5693c7c2f14ba8cf67053ca029e5  # tag 5.82
REPO=https://github.com/bluez/bluez
PATCH="$(cd "$(dirname "$0")" && pwd)/bluez-position.patch"
PROGRAM=/usr/local/libexec/bluetoothd-position
DROPIN=/etc/systemd/system/bluetooth.service.d/position.conf

restart() {
    sudo systemctl daemon-reload
    sudo systemctl restart bluetooth
}

if [ "${1:-}" = "--remove" ]; then
    sudo rm -f "$DROPIN" "$PROGRAM"
    restart
    echo "Removed. Restart the Pi."
    exit
fi

# The command of the original service, with its options
unit=$(systemctl show -p FragmentPath --value bluetooth.service)
command=$(sed -n 's/^ExecStart=//p' "$unit" | tail -n 1)
original=${command%% *}
options=${command#"$original"}
installed=$("$original" --version)
if [ "$installed" != "$VERSION" ]; then
    echo "This Pi has BlueZ $installed, but the patch is for $VERSION. Nothing changed." >&2
    exit 1
fi

sudo apt-get update
sudo apt-get install -y git build-essential autoconf automake libtool pkg-config \
    libglib2.0-dev libdbus-1-dev libudev-dev libsystemd-dev systemd-dev

work=$(mktemp -d /var/tmp/bluez-position.XXXXXX)
trap 'rm -rf "$work"' EXIT
git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$VERSION" "$REPO" "$work/bluez"
cd "$work/bluez"
if [ "$(git rev-parse HEAD)" != "$COMMIT" ]; then
    echo "The BlueZ source is not the expected version. Nothing changed." >&2
    exit 1
fi
git apply "$PATCH"
./bootstrap
./configure --prefix=/usr --sysconfdir=/etc --localstatedir=/var --libexecdir=/usr/libexec \
    --disable-client --disable-obex --disable-tools --disable-monitor --disable-cups \
    --disable-manpages --disable-test
make -j"$(nproc)"
[ "$(src/bluetoothd --version)" = "$VERSION" ]

sudo install -D -m 755 src/bluetoothd "$PROGRAM"
sudo mkdir -p "$(dirname "$DROPIN")"
printf '[Service]\nExecStart=\nExecStart=%s%s\n' "$PROGRAM" "$options" | sudo tee "$DROPIN" >/dev/null
if ! restart || ! systemctl is-active --quiet bluetooth; then
    sudo rm -f "$DROPIN" "$PROGRAM"
    restart
    echo "The new program did not start. The Pi uses the original program again." >&2
    exit 1
fi
echo "Installed. Restart the Pi."
