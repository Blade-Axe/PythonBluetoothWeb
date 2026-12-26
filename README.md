# RaspberryPi bluetooth reciever and song viewer

This is a "simple" project that captures song info from incoming bluez and bluetoothctl streams and displays it on a nice local web page

## Requirements:
- A RaspberryPi running desktop RaspberryPiOS Trixie
- An internet connection
- A Bluetooth connection (using bluez). An ASUS USB-BT500 USB adapter is recommended, because the onboard chip is not reliable
- a discogs personal access token

## Setup:
- run:
- sudo apt update
- sudo apt install bluez bluez-tools libspa-0.2-bluetooth python3-venv
- in your ~/ directory make a folder called hifi-bt-sys
- put the app.py and index.html in the directory
- in hifi-bt-sys run:
- python3 -m venv venv
- venv/bin/pip install dbus-fast aiohttp
- go back to your home folder and make sure your bt-a2dp-fix.py file is there
- copy it over
- sudo cp bt-a2dp-fix.py /usr/local/bin/
- same for the service
- sudo cp bt-a2dp-fix.service /etc/systemd/system/
- sudo systemctl enable bt-a2dp-fix
- this reconnects a phone when its audio stream fails
- put main.conf in /etc/bluetooth/main.conf
- sudo systemctl restart bluetooth
- sudo cp bt-adapter-setup.py /usr/local/bin/
- same for /etc/systemd/system/bt-agent.service
- sudo systemctl enable --now bt-agent
- check what id the hdmi port is on:
- wpctl status
- Find the HDMI sink in the Sinks list
- wpctl set-default <ID>
- Create ~/.config/labwc/autostart
- "$HOME/hifi-bt-sys/venv/bin/python" "$HOME/hifi-bt-sys/app.py" &
sh -c 'sleep 5; chromium --kiosk --noerrdialogs --disable-infobars http://localhost:8080' &
- put your discogs personal access token at the top of app.py where it says DISCOGS_TOKEN
- save
- sudo reboot

should all work now

## If the position does not follow an iPhone or iPad

An Apple device does not tell the Pi when you move the playhead, and BlueZ 5.82 does not ask for the position during a song. This script builds a BlueZ program that asks once a second. It needs an internet connection, and the build can take some minutes. The music stops when the Bluetooth service restarts.

```
bash bg-processes/install-bluez-position.sh
sudo reboot
```

To see that it works, play music on the Apple device, then run `journalctl -b -u bluetooth | grep "poll the position"`.

To use the original program again, run `bash bg-processes/install-bluez-position.sh --remove`, then `sudo reboot`. Do this also when Raspberry Pi OS gets a BlueZ version later than 5.82: this script keeps the Pi on the 5.82 program until you remove it.

## Change from the onboard chip to the ASUS USB-BT500

Do these steps on a Pi that already has the setup above. Run the commands in the folder of this repository.

1. Put the adapter in a USB port.
2. Install the firmware for the adapter, and get the latest updates. On a Pi 5, old bootloaders can damage the firmware download to this type of adapter.
   ```
   sudo apt update && sudo apt full-upgrade
   sudo apt install firmware-realtek
   sudo rpi-eeprom-update -a
   ```
3. Copy the new files.
   ```
   sudo cp bg-processes/bt-adapter-setup.py bg-processes/bt-a2dp-fix.py /usr/local/bin/
   sudo cp bg-processes/bt-agent.service bg-processes/bt-a2dp-fix.service /etc/systemd/system/
   sudo cp bg-processes/main.conf /etc/bluetooth/main.conf
   sudo systemctl daemon-reload
   sudo systemctl enable bt-agent bt-a2dp-fix
   ```
4. Turn off the onboard chip, then restart. Wi-Fi continues to work.
   ```
   printf '\n[all]\ndtoverlay=disable-bt\n' | sudo tee -a /boot/firmware/config.txt
   sudo reboot
   ```
5. Make sure that the Pi uses the adapter.
   ```
   lsusb | grep 0b05:190e
   sudo dmesg | grep -i rtl
   journalctl -b -u bt-agent
   bluetoothctl show
   ```
   The bt-agent log must show `(USB)` and `broadcasts hi-fi-connect`. `bluetoothctl show` must show `Alias: hi-fi-connect`, `Powered: yes` and `Discoverable: yes`.
6. On each phone, forget the old hi-fi-connect, then pair again. The USB adapter has a different address.
7. On each phone, play music, disconnect, then connect again from the phone. The music must play each time.

### If a phone connects but no music plays

The Pi no longer disconnects and reconnects each phone. It does this only after the audio stream of that phone fails. To do it for all phones again:

```
echo BOUNCE_ALL=1 | sudo tee /etc/default/bt-a2dp-fix
sudo systemctl restart bt-a2dp-fix
```

To turn it off again, use `BOUNCE_ALL=0`.

### If a phone must pair again

Select "Forget" for hi-fi-connect on the phone, then pair again. The Pi accepts the new pairing. If the fault occurs often, save the log of that time:

```
journalctl -b -u bluetooth -u bt-agent -u bt-a2dp-fix --no-pager > ~/bt-log.txt
```

`JustWorksRepairing = always` in `main.conf` lets a phone pair again without a question on the Pi. A person near the Pi can use this to replace the pairing of a phone. The Pi already accepts all phones that are near.

### To use the onboard chip again

Remove `dtoverlay=disable-bt` from `/boot/firmware/config.txt`, set `BOUNCE_ALL=1` as above, remove the adapter, and restart.
