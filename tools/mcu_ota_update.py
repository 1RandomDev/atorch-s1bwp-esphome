#!/usr/bin/env python3
"""Write a firmware to the primary MCU of the Atorch S1BWP over WiFi.

ESPHome with the tuya_mcu_ota component has to run on the WiFi module, and its
update mode has to be enabled before every call. The firmware file can be a
complete flash dump, an image made with jieli_image.py or an official update
from mcu_tuya_download.py. Only the firmware part of a dump is sent.

Without a file, the script only shows the installed version.
"""

import argparse
import json
from pathlib import Path
import re
import socket
import struct
import sys
import time

from jieli_image import Image, ImageError

DEFAULT_PORT = 6054

CMD_PRODUCT_QUERY = 0x01
CMD_OTA_START = 0x0A
CMD_OTA_DATA = 0x0B

REPLY_TIMEOUT = 5.0
ATTEMPTS = 3

# Update protocol of the Atorch boot loader (from its disassembly):
# The running firmware does not answer OTA_START, it restarts into the boot loader. That one reports the version below.
# It answers OTA_START after erasing the old firmware, and then counts the data packets. It only uses their offset to
# detect the end, so a packet must never be sent twice. After an error everything has to start again with OTA_START.
LOADER_VERSION = "1.0.0"
CHUNK_SIZE = 256
LOADER_TIMEOUT = 30.0
ERASE_TIMEOUT = 50.0  # the ESPHome component disconnects idle clients after 60 s
CHUNK_TIMEOUT = 10.0
VERSION_TIMEOUT = 60.0


class UpdateError(Exception):
    pass


def build_frame(command: int, payload: bytes = b"") -> bytes:
    frame = b"\x55\xaa\x00" + bytes([command]) + struct.pack(">H", len(payload)) + payload
    return frame + bytes([sum(frame) & 0xFF])


class McuLink:
    """Tuya serial protocol, tunnelled over TCP."""

    def __init__(self, host: str, port: int) -> None:
        try:
            self.sock = socket.create_connection((host, port), timeout=10)
        except OSError as err:
            raise UpdateError(
                f"Cannot connect to {host}:{port} ({err}). Press 'Enable MCU update mode' first."
            ) from err
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.buffer = bytearray()

    def close(self) -> None:
        self.sock.close()

    def send(self, command: int, payload: bytes = b"") -> None:
        try:
            self.sock.settimeout(10)
            self.sock.sendall(build_frame(command, payload))
        except OSError as err:
            raise UpdateError(f"Connection to the device lost: {err}") from err

    def _next_frame(self) -> tuple[int, bytes] | None:
        while True:
            start = self.buffer.find(b"\x55\xaa")
            if start < 0:
                del self.buffer[:-1]
                return None
            del self.buffer[:start]
            if len(self.buffer) < 6:
                return None
            end = 6 + struct.unpack_from(">H", self.buffer, 4)[0] + 1
            if end > 1024:  # no MCU frame is that long, resynchronise
                del self.buffer[:1]
                continue
            if len(self.buffer) < end:
                return None
            frame = bytes(self.buffer[:end])
            if sum(frame[:-1]) & 0xFF != frame[-1]:
                del self.buffer[:1]
                continue
            del self.buffer[:end]
            return frame[3], frame[6:-1]

    def receive(self, command: int, timeout: float) -> bytes | None:
        """Wait for a frame; returns its payload, None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            while (frame := self._next_frame()) is not None:
                if frame[0] == command:
                    return frame[1]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(1024)
            except TimeoutError:
                return None
            except OSError as err:
                raise UpdateError(f"Connection to the device lost: {err}") from err
            if not data:
                raise UpdateError("The device closed the connection")
            self.buffer += data

    def request(self, command: int, payload: bytes = b"") -> bytes:
        for _ in range(ATTEMPTS):
            self.send(command, payload)
            if (reply := self.receive(command, REPLY_TIMEOUT)) is not None:
                return reply
        raise UpdateError(f"The MCU did not answer command 0x{command:02X}")

    def product(self) -> dict:
        return parse_product(self.request(CMD_PRODUCT_QUERY))


def parse_product(payload: bytes) -> dict:
    try:
        info = json.loads(payload)
        return {"p": str(info["p"]), "v": str(info["v"])}
    except (ValueError, KeyError, TypeError) as err:
        raise UpdateError(f"Unexpected product information: {payload!r}") from err


def load_firmware(path: Path) -> tuple[Image, str]:
    """Check a firmware file; returns the image and the version it reports."""
    try:
        image = Image(path.read_bytes())
    except ImageError as err:
        raise UpdateError(f"{path}: {err}") from err
    match = re.search(rb'"v":"\0+([0-9.]+)\0', image.area)
    if match is None:
        raise UpdateError(f"{path}: no Tuya version found, this is not a firmware for this device")
    version = match[1].decode()
    if version == LOADER_VERSION:
        raise UpdateError(f"Version {version} is used by the boot loader, change the version of the firmware")
    return image, version


def enter_loader(link: McuLink, size: int) -> None:
    """Restart the MCU into its boot loader. Nothing is erased yet."""
    link.send(CMD_OTA_START, struct.pack(">I", size))
    deadline = time.monotonic() + LOADER_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(1)
        link.send(CMD_PRODUCT_QUERY)
        reply = link.receive(CMD_PRODUCT_QUERY, 2.0)
        if reply is not None and parse_product(reply)["v"] == LOADER_VERSION:
            return
    raise UpdateError("The boot loader did not start, nothing was changed")


def send_image(link: McuLink, image: bytes) -> bool:
    """Erase the old firmware and send the new one; returns False if an answer is missing."""
    # The answer to this query comes after everything that was sent before is done
    link.send(CMD_PRODUCT_QUERY)
    if link.receive(CMD_PRODUCT_QUERY, ERASE_TIMEOUT) is None:
        return False
    print("Erasing the old firmware")
    link.send(CMD_OTA_START, struct.pack(">I", len(image)))
    if link.receive(CMD_OTA_START, ERASE_TIMEOUT) is None:
        return False
    for offset in range(0, len(image), CHUNK_SIZE):
        chunk = image[offset : offset + CHUNK_SIZE]
        link.send(CMD_OTA_DATA, struct.pack(">I", offset) + chunk)
        if link.receive(CMD_OTA_DATA, CHUNK_TIMEOUT) is None:
            print()
            return False
        done = offset + len(chunk)
        print(f"\rWriting: {done}/{len(image)} bytes ({100 * done // len(image)} %)", end="", flush=True)
    print()
    # An empty chunk finishes the update, the result is checked with the version
    link.send(CMD_OTA_DATA, struct.pack(">I", len(image)))
    return True


def transfer(link: McuLink, image: bytes) -> None:
    for attempt in range(1, ATTEMPTS + 1):
        if send_image(link, image):
            return
        print(f"No answer from the boot loader (attempt {attempt} of {ATTEMPTS})")
    raise UpdateError("The boot loader does not answer")


def wait_for_version(link: McuLink, expected: str) -> None:
    """Wait until the MCU runs the new firmware."""
    deadline = time.monotonic() + VERSION_TIMEOUT
    version = None
    while time.monotonic() < deadline:
        time.sleep(2)
        link.send(CMD_PRODUCT_QUERY)
        reply = link.receive(CMD_PRODUCT_QUERY, 3.0)
        if reply is None:
            continue
        try:
            version = parse_product(reply)["v"]
        except UpdateError:
            continue
        if version == expected:
            return
    if version is None:
        raise UpdateError("The MCU does not answer after the update")
    if version == LOADER_VERSION:
        raise UpdateError("The MCU is still in its boot loader")
    raise UpdateError(f"The MCU reports version {version}, expected {expected}")


def run(args: argparse.Namespace) -> None:
    if args.firmware:
        image, version = load_firmware(args.firmware)
        print(f"New firmware: {image.describe()}, reports version {version}")

    link = McuLink(args.host, args.port)
    try:
        info = link.product()
        in_loader = info["v"] == LOADER_VERSION
        print(f"Device: product {info['p']}, " + ("boot loader" if in_loader else f"MCU version {info['v']}"))
        if not args.firmware:
            return
        if info["p"].encode() not in image.area:
            raise UpdateError("The firmware was made for another product")
        if not args.yes:
            print(
                "The old firmware will be erased, the settings are kept. The relay may switch while the MCU restarts.\n"
                "Do not cut the power or stop the script during the update."
            )
            if input("Type 'yes' to flash the MCU: ").strip().lower() != "yes":
                raise UpdateError("Cancelled, nothing was changed")
        if not in_loader:
            print("Starting the boot loader")
            enter_loader(link, len(image.data))
        try:
            transfer(link, image.data)
            print("All data was sent, waiting for the MCU to restart...")
            wait_for_version(link, version)
        except (UpdateError, KeyboardInterrupt) as err:
            raise UpdateError(
                f"{str(err) or 'Interrupted'}\nThe firmware of the MCU may be INCOMPLETE. Do not cut the power, press "
                "'Enable MCU update mode' again\nand repeat the command. If that is not possible, write the firmware "
                "over USB."
            ) from err
        print(f"Update successful, the MCU now runs version {version}")
    finally:
        link.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Write a firmware to the primary MCU of the Atorch S1BWP over WiFi.")
    parser.add_argument("host", help="host name or IP address of the ESPHome device")
    parser.add_argument("firmware", type=Path, nargs="?",
                        help="flash dump or firmware image (default: only show the installed version)")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT,
                        help=f"port of the update mode (default: {DEFAULT_PORT})")
    parser.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()
    try:
        run(args)
    except (UpdateError, OSError) as err:
        print(f"\nError: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
