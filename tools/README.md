# MCU firmware tools

Read, change and write the firmware of the main microcontroller (JieLi AC6321A) of the Atorch S1BWP.

| File | Purpose |
| ---- | ------- |
| [mcu_ota_update.py](mcu_ota_update.py) | Writes a firmware over WiFi through ESPHome |
| [mcu_usb_update.py](mcu_usb_update.py) | Writes a firmware over USB with the boot loader of Atorch |
| [mcu_tuya_download.py](mcu_tuya_download.py) | Downloads official updates from the Tuya cloud |
| [jieli_flash.py](jieli_flash.py) | Reads and writes the flash over USB, also if the installed one does not start |
| [jieli_image.py](jieli_image.py) | Checks, decrypts and rebuilds firmware images |
| [jieli-usb-key/](jieli-usb-key/) | ESP32-C3 sketch for `jieli_flash.py`. It sends the "USB key" that makes the boot ROM of the chip start its download mode `UBOOT1.00` |

> [!CAUTION]
> Disconnect the S1BWP from the mains before you connect anything to its USB port. Its low voltage side is live while it is on mains power. Power it only over USB.

**Tested on an S1BWP with firmware 1.0.7:** reading with both start modes, writing with `mcu_ota_update.py` and `mcu_usb_update.py`. **Writing with `jieli_flash.py` has only been tested with a simulated device so far.**

| | Connection | ESP32-C3 needed | Read | Write | Works if the firmware does not start |
| --- | --- | --- | --- | --- | --- |
| `mcu_ota_update.py` | WiFi | no | no | yes | no |
| `mcu_usb_update.py` | USB | no | no | yes | no |
| `jieli_flash.py` | USB | yes | yes | yes, with check of the flash content | yes |

Make a dump before you write anything. The boot loader of Atorch cannot read the firmware, and without a dump there is no way back.

All commands on this page are run in this directory (`tools`).

All scripts that write a firmware ask for confirmation. Use `--yes` to skip it, for example in your own scripts. The checks of the file and the device still apply.

## Setup of the ESP32-C3

Only needed for `jieli_flash.py`. The other scripts need no additional hardware. Only `mcu_tuya_download.py` needs additional packages, see the [main README](../README.md#installing-an-official-update).

You need Linux, an ESP32-C3 board and two 100 Ω resistors.

### Wiring

The ESP32-C3 is connected in parallel to the USB cable between the S1BWP and the PC, and to the PC with its own USB cable.

| USB line of the S1BWP | ESP32-C3 |
| --------------------- | -------- |
| D+ | GPIO6 through 100 Ω |
| D- | GPIO7 through 100 Ω |
| GND | GND |
| 5 V | **not connected** |

Connect the S1BWP directly to a USB port of the mainboard. Traffic of other devices on a hub can disturb the start of the download mode.

### Software

```sh
pip3 install platformio pyserial crcmod pycryptodomex
git clone https://github.com/kagaimiq/jl-uboot-tool.git
git -C jl-uboot-tool checkout adb3f18

# Install the sketch on the ESP32-C3
pio run -d jieli-usb-key -t upload
```

Boards with a USB to serial converter (CH340, CP2102, ...) need `pio run -d jieli-usb-key -e uart -t upload`, and `--port /dev/ttyUSB0` for `jieli_flash.py`.

Your user needs access to the serial port and to `/dev/sg*`, on most distributions through the groups `dialout` and `disk`.

## Read the firmware

There are two ways to start the download mode. Both give the same result. The screen of the S1BWP stays black in the download mode.

### Mode 1: restart over USB (`--start hid`)

For a device whose normal firmware works. The script restarts the chip with the USB command of the Atorch update function.

1. Connect the ESP32-C3 and the S1BWP to the PC and wait until the S1BWP has started normally.
2. Run:
   ```sh
   python3 jieli_flash.py --read --start hid
   ```

### Mode 2: connect the power (`--start power`)

Also for a device whose firmware does not start any more, because the boot ROM checks for the key before it starts the firmware.

1. Disconnect the S1BWP from USB. The wires to the ESP32-C3 stay connected.
2. Connect the ESP32-C3 to the PC and run:
   ```sh
   python3 jieli_flash.py --read --start power --window 60
   ```
3. Connect the S1BWP to the PC when the script asks for it.

Without `--start`, the script uses mode 1 if it finds a running S1BWP and mode 2 otherwise.

### Result

The flash is read twice and only saved if both passes are identical. `--read` creates a file like `bd19_key8D07_1024KB_20261228-193026.bin` in the current directory. To choose the file yourself, add its path:

```sh
python3 jieli_flash.py --read backups/mcu_backup.bin
```

An existing file is never overwritten. Keep a copy of the dump in another place, it is the only backup of your firmware and settings.

Disconnect the S1BWP from USB to start its normal firmware again.

## Write a firmware over WiFi

ESPHome with the `tuya_mcu_ota` component has to run on the WiFi module. Press "Enable MCU update mode" in Home Assistant, then run within 5 minutes:

```sh
python3 mcu_ota_update.py atorch-s1bwp.local firmware.bin
```

Without a file, the script only shows the installed version. That needs the update mode as well. The [main README](../README.md#updating-the-primary-mcu) describes the update mode, what to do after an interruption, and how to download official updates.

## Write a firmware over USB

Needs Linux. This uses the same boot loader and protocol as the update function of the Atorch PC application. Connect the S1BWP to the PC with a USB cable, wait until it has started normally and run:

```sh
# Only check the file and the device
python3 mcu_usb_update.py --dry-run firmware.bin

# Write the firmware
python3 mcu_usb_update.py firmware.bin
```

The file can be a complete dump or an image made with `jieli_image.py`. The script checks its checksums and model, asks for confirmation, sends the firmware and waits until the device has started it. Only the firmware is sent, even from a complete dump. The settings of the device stay as they are.

**If the update is interrupted,** leave the S1BWP connected and run the same command again. If it has lost its power, the old firmware is gone and the boot loader may not start any more. Then write the firmware with the ESP32-C3 and [mode 2](#mode-2-connect-the-power---start-power).

Without a file, the script only starts the boot loader. Disconnect the device from power to leave it.

## Write a firmware over USB with the ESP32-C3

Use `--write` with a file instead of `--read`. The start modes are the same as for [reading](#read-the-firmware). The script does not make a backup, so read the flash once before you change anything:

```sh
python3 jieli_flash.py --write firmware.bin --start hid
```

The file can be a complete dump or an image made with `jieli_image.py`. The script

1. checks all checksums of the file,
2. reads the flash and refuses the file if its chip key or boot loader differs from the device, which is the case for images of other models,
3. shows both firmware versions and asks for confirmation,
4. writes the changed 4 KB sectors and checks the flash content.

Only the firmware is written, even from a complete dump. The settings of the device stay as they are, and the boot loader is only written if it is damaged.

**First test:** write your own unmodified dump. The script should report that there is nothing to write. Then try a small visible change.

### If something goes wrong

- **The script reports an incomplete firmware:** leave the device connected and run the same command again.
- **The device does not answer or does not start:** write your dump with mode 2:
  ```sh
  python3 jieli_flash.py --write <your dump>.bin --start power --window 60
  ```

## Change a firmware

```sh
# Show the version and check the checksums
python3 jieli_image.py info <your dump>.bin

# Cut out the firmware and decrypt it
python3 jieli_image.py unpack <your dump>.bin firmware.plain

# ... change firmware.plain, its size has to stay the same ...

# Update the checksums and encrypt it again
python3 jieli_image.py pack firmware.plain firmware.bin
```

Offset `0x4000` in the unpacked file is CPU address `0x1E00000`. The first `0x4000` bytes are the boot loader and must not be changed. The version must not be changed to `1.0.0`, the boot loader uses it.

## Flash layout of the S1BWP

| Address | Content |
| ------- | ------- |
| `0x00000` | Boot loader |
| `0x04000` | Firmware, encrypted with the chip key (`0x8D07`) |
| `0x83000` | End of the firmware, unused |
| `0xD7000` | Settings and stored values of the device, up to the end of the flash |

## Troubleshooting

| Message or symptom | Solution |
| ------------------ | -------- |
| `found 0 ESP32-C3 USB ports` | Connect the ESP32-C3 or select its port with `--port` |
| No answer from the ESP32 | Close other programs that use the port, install the sketch again |
| `the ESP32 does not see the device on D+/D-` | Check the wiring. Send `LINES` in `pio device monitor`: D+ has to be near 100 % and D- near 0 % while the normal firmware runs |
| `the PC could not talk to it` | Disconnect the device and try again, also on another USB port |
| `The device has started normally` in mode 2 | Try again, then with `--pause 3000` or `--pause 300` |
| No reaction in mode 2 | Try `--swap` in case D+ and D- are swapped. Mode 1 detects this automatically |
| No access to `/dev/sg*` | Add your user to the group `disk` or run the script as root |

## References

- [USB_KEY protocol](https://kagaimiq.github.io/jielie/isp/usb/usb-key.html) and [jl-uboot-tool](https://github.com/kagaimiq/jl-uboot-tool) by kagaimiq
- [deck-macropad](https://github.com/vv7r/deck-macropad), which uses the same method for another device with this chip
