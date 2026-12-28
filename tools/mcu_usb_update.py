#!/usr/bin/env python3
"""Write a firmware to an Atorch device (USB HID 0483:5750) with its own boot loader.

Uses the update protocol of the Atorch BW150 PC application, no other hardware
is needed. The firmware file can be a complete flash dump or an image made with
jieli_image.py. Only the firmware part of a dump is sent.

Without a file, the script only restarts the device into its boot loader.

The boot loader cannot read the flash. Make a dump with jieli_flash.py before
the first update, it is the only way back to the original firmware.

Protocol: every USB packet has 64 bytes. The first one is 0x55 (from the PC) or
0xAA (from the device) and is followed by type, length, content and a CRC16.
  AA  start: number of data packets (2), size of an incomplete last packet (1)
      The device erases the old firmware and answers BB.
  CC  data: packet number (2), up to 58 bytes. The answer is DD, for the last
      packet EE. The device answers FF when everything is written and restarts.
  11  answer to a firmware that is too large
"""
import argparse
import os
import select
import struct
import sys
import time
from pathlib import Path

from jieli_image import Image, ImageError

VID_PID = "0483:5750"
REPORT_SIZE = 64
ENTER_BOOTLOADER = bytes.fromhex("55 05 09 02 00 00 00 ee ff")

PREFIX_HOST = 0x55
PREFIX_DEVICE = 0xAA
START, DATA = 0xAA, 0xCC
STARTED, RECEIVED, RECEIVED_LAST, FINISHED, REFUSED = 0xBB, 0xDD, 0xEE, 0xFF, 0x11
DATA_SIZE = 58

ERASE_TIMEOUT = 60
PACKET_TIMEOUT = 2
PACKET_ATTEMPTS = 3
RESTART_TIMEOUT = 20


class UpdateError(Exception):
    pass


def find_hidraw():
    """Return [(device node, name)] of all matching HID devices."""
    vid, pid = VID_PID.upper().split(":")
    found = []
    for path in Path("/sys/class/hidraw").iterdir():
        try:
            info = dict(line.split("=", 1) for line in (path / "device/uevent").read_text().splitlines() if "=" in line)
        except OSError:
            continue  # just disconnected
        if info.get("HID_ID", "").upper().endswith(f"{vid:0>8}:{pid:0>8}"):
            found.append((f"/dev/{path.name}", info.get("HID_NAME", "?")))
    return found


def open_device(node):
    return os.open(node, os.O_RDWR | os.O_NONBLOCK)


def write_report(fd, data):
    os.write(fd, b"\0" + data.ljust(REPORT_SIZE, b"\0"))  # the leading zero means "no report id"


def crc16(data):
    """CRC-16/MODBUS."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ (0xA001 if crc & 1 else 0)
    return crc


def build_packet(kind, content):
    packet = bytes([kind, len(content) + 4]) + content
    packet += struct.pack("<H", crc16(packet))
    # A full data packet is one byte too long with its CRC. The boot loader does not check the CRC of data packets,
    # and the PC application cuts off the last byte as well.
    return (bytes([PREFIX_HOST]) + packet)[:REPORT_SIZE]


def wait_for_device(state, timeout):
    """Wait until exactly one device has the given state ("APP" or "IAP") and can be opened."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        found = find_hidraw()
        if len(found) == 1 and found[0][1].startswith(state) and os.access(found[0][0], os.R_OK | os.W_OK):
            return found[0]
        time.sleep(0.1)
    return None


def model_name(text):
    """Return for example "S1W" for "APP ATORCH S1W V1.0.7"."""
    words = text.split()
    return words[words.index("ATORCH") + 1] if "ATORCH" in words[:-1] else None


def enter_bootloader(node):
    fd = open_device(node)
    try:
        write_report(fd, ENTER_BOOTLOADER)
    finally:
        os.close(fd)
    device = wait_for_device("IAP", 10)
    if device is None:
        raise UpdateError("the boot loader did not start, nothing was changed")
    print(f"Boot loader: {device[1]}")
    return device[0]


class Updater:
    def __init__(self, fd):
        self.fd = fd
        self.started = False

    def receive(self, kinds, timeout, number=None):
        """Wait for one of the packet types, for data packets with the given number."""
        end = time.monotonic() + timeout
        while (remaining := end - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], remaining)[0]:
                break
            report = os.read(self.fd, REPORT_SIZE)
            if len(report) < 5 or report[0] != PREFIX_DEVICE:
                continue
            if report[1] == REFUSED:
                raise UpdateError("the boot loader refused the firmware")
            if report[1] in kinds and number in (None, struct.unpack_from("<H", report, 3)[0]):
                return report[1]
        return None

    def run(self, data):
        count = -(-len(data) // DATA_SIZE)
        while select.select([self.fd], [], [], 0)[0]:
            os.read(self.fd, REPORT_SIZE)

        print("Erasing the old firmware")
        self.started = True
        write_report(self.fd, build_packet(START, struct.pack("<HB", count, len(data) % DATA_SIZE)))
        if self.receive([STARTED], ERASE_TIMEOUT, count) is None:
            raise UpdateError("the boot loader did not answer to the start of the update")

        for number in range(count):
            part = data[number * DATA_SIZE:(number + 1) * DATA_SIZE]
            self.send_data(number, part, RECEIVED_LAST if number == count - 1 else RECEIVED)
            if number % 50 == 0 or number == count - 1:
                print(f"\rWriting: {(number + 1) * 100 // count} %", end="", flush=True)
        print()
        try:
            self.receive([FINISHED], 10)
        except OSError:
            pass  # already restarting, the caller checks the result

    def send_data(self, number, part, answer):
        packet = build_packet(DATA, struct.pack("<H", number) + part)
        for _ in range(PACKET_ATTEMPTS):
            write_report(self.fd, packet)  # the boot loader ignores a packet that it already has
            if self.receive([answer], PACKET_TIMEOUT, number):
                return
        raise UpdateError(f"no answer to packet {number}")


def update(image, node, name):
    if name.startswith("APP"):
        node = enter_bootloader(node)
        time.sleep(2)  # the PC application waits as well
    fd = open_device(node)
    updater = Updater(fd)
    try:
        updater.run(image.data)
    except (UpdateError, OSError, KeyboardInterrupt) as e:
        text = str(e) or type(e).__name__
        if updater.started:
            text += ("\nThe firmware on the device is probably INCOMPLETE. Leave the device connected and start the same "
                     "command again.\nIf that is not possible, write the firmware with jieli_flash.py "
                     "--start power --write")
        raise UpdateError(text) from None
    finally:
        os.close(fd)

    print("All data was sent, waiting for the restart")
    device = wait_for_device("APP", RESTART_TIMEOUT)
    if device is None:
        raise UpdateError("the new firmware did not start. Disconnect the device from power and connect it again. If it "
                          "still does not\nstart, use jieli_flash.py --start power --write")
    print(f"Running firmware: {device[1]}")
    if not device[1].endswith(image.model):
        raise UpdateError(f"expected {image.model}")
    print("The update was successful.")


def main():
    parser = argparse.ArgumentParser(description="Write a firmware to an Atorch device with its own boot loader.")
    parser.add_argument("firmware", type=Path, nargs="?",
                        help="flash dump or firmware image (default: only start the boot loader)")
    parser.add_argument("--dry-run", action="store_true", help="only check the device and the file")
    parser.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()

    try:
        image = None
        if args.firmware:
            image = Image(args.firmware.read_bytes())
            print(f"New firmware: {image.describe()}")
        found = find_hidraw()
        if len(found) != 1:
            raise UpdateError(f"expected exactly one {VID_PID} HID device, found {len(found)}: {found}")
        node, name = found[0]
        print(f"Device:       {name} ({node})")
        if not name.startswith(("APP", "IAP")):
            raise UpdateError("unknown device")

        if image is None:
            if name.startswith("IAP"):
                print("The device is in its boot loader already. Disconnect it from power to start the normal firmware.")
            elif not args.dry_run:
                enter_bootloader(node)
            return
        if model_name(name) is None or model_name(name) != model_name(image.model):
            raise UpdateError("the firmware was made for another model, nothing was changed")
        if args.dry_run:
            print("The firmware fits to the device")
            return
        print("The old firmware will be erased, the settings are kept. Make sure that you have a dump of it.\n"
              "Do not disconnect the device or stop the script during the update.")
        if not args.yes and input("Type 'write' to continue: ").strip() != "write":
            print("Cancelled, nothing was changed")
            return
        update(image, node, name)
    except (UpdateError, ImageError, OSError) as e:
        sys.exit(f"\nError: {e}")


if __name__ == "__main__":
    main()
