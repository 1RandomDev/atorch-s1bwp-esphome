#!/usr/bin/env python3
"""Read or write the firmware of a JieLi AC632N (e.g. AC6321A in the Atorch S1BWP) over USB.

1. The ESP32-C3 (see jieli-usb-key/src/main.cpp) sends the USB key while the
   chip starts, so that its boot ROM opens the USB download mode "UBOOT1.00".
2. A loader from jl-uboot-tool is copied to the RAM of the chip.
3. The flash is read twice, both passes have to be identical.
4. --read saves it in a file. --write replaces the firmware after a confirmation
   (--yes skips it) and reads it back. It does not make a backup. The settings
   are never written, the boot loader only if it is damaged.

Every command is checked against a list of allowed ones before it is sent.
Without --write, none of them can change the flash. See README.md.

The chip is started either by the HID command of the Atorch firmware (--start
hid) or by connecting its power supply (--start power).
"""
import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

from jieli_image import AREA, Image, ImageError, boot_header_valid
from mcu_usb_update import ENTER_BOOTLOADER, REPORT_SIZE, find_hidraw

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR / "jl-uboot-tool"))

try:
    import serial
    from serial.tools import list_ports
    from jltech.uboot import JL_LoaderV2, JL_UBOOT
    from scsiio import SCSIDev
    from scsiio.common import SCSIException
except ImportError as e:
    sys.exit(f"Error: {e}\nNeeded: pip3 install pyserial crcmod pycryptodomex, and in {TOOLS_DIR}:\n"
             "git clone https://github.com/kagaimiq/jl-uboot-tool.git && git -C jl-uboot-tool checkout adb3f18")

ESP32_USB_ID = (0x303A, 0x1001)
LOADER = TOOLS_DIR / "jl-uboot-tool/data/loaderblobs/usb/bd19loader.bin"
LOADER_SHA256 = "faa1b519a3ff1b082f11ccafac8c73d31150161ac972ef9f1934002bcbb8df4f"
LOADER_ADDRESS = 0x2000
LOADER_BLOCK = 512
LOADER_ARGUMENT = 1  # SPI NOR flash with the default settings
SECTOR = 0x1000
ATTEMPTS = 3


class GuardedDevice:
    """Passes only known commands to the chip and allows flash writes only to selected sectors."""

    INQUIRY = 0x12
    ROM_WRITE_MEMORY = 0xFB06
    ROM_JUMP = 0xFB08
    LOADER_READ = {0xFD05: "flash", 0xFC09: "chip key", 0xFC0A: "online device", 0xFC14: "USB buffer size"}
    LOADER_ERASE_SECTOR = 0xFB01
    LOADER_WRITE_FLASH = 0xFB04

    def __init__(self, device, loader_size):
        self.device = device
        self.loader_size = loader_size
        self.loader_running = False
        self.short_reads = 0
        self.writable_sectors = frozenset()

    def execute(self, cdb, data_out, data_in, *args, **kwargs):
        if not self.allowed(cdb):
            raise RuntimeError(f"Refused to send the command {bytes(cdb).hex(' ')}")
        missing = self.device.execute(cdb, data_out, data_in, *args, **kwargs)
        if missing and self.loader_running and self.LOADER_READ.get(int.from_bytes(cdb[:2], "big")) == "flash":
            self.short_reads += 1
        return missing

    def allowed(self, cdb):
        if cdb[0] == self.INQUIRY:
            return True
        command = int.from_bytes(cdb[:2], "big")
        address = int.from_bytes(cdb[2:6], "big")
        size = int.from_bytes(cdb[6:8], "big")
        if self.loader_running:
            sector = address - address % SECTOR
            if command == self.LOADER_ERASE_SECTOR:
                return address == sector and sector in self.writable_sectors
            if command == self.LOADER_WRITE_FLASH:
                return sector in self.writable_sectors and address + size <= sector + SECTOR
            return command in self.LOADER_READ
        if command == self.ROM_WRITE_MEMORY:
            return LOADER_ADDRESS <= address and address + size <= LOADER_ADDRESS + self.loader_size
        return command == self.ROM_JUMP and address == LOADER_ADDRESS


class Esp32:
    def __init__(self, port):
        if port is None:
            ports = [p.device for p in list_ports.comports() if (p.vid, p.pid) == ESP32_USB_ID]
            if len(ports) != 1:
                sys.exit(f"Error: found {len(ports)} ESP32-C3 USB ports {ports}, select one with --port")
            port = ports[0]
        try:
            self.serial = serial.Serial(port, 115200, timeout=0.5)
        except serial.SerialException as e:
            sys.exit(f"Error: {e}")
        # Opening the port can restart the board, which then prints its boot messages first
        for _ in range(10):
            self.send("PING")
            while line := self.serial.readline():
                if line.strip() == b"PONG 2":
                    print(f"ESP32: ready on {port}")
                    return
                if line.strip() == b"PONG":
                    sys.exit("Error: the sketch on the ESP32 is outdated, install it again: pio run -t upload")
        sys.exit(f"Error: no answer from the ESP32 on {port}, is the sketch installed?")

    def send(self, line):
        self.serial.write(line.encode() + b"\n")

    def wait_for(self, prefixes, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            line = self.serial.readline().decode(errors="replace").strip()
            if line:
                print(f"ESP32: {line}")
            if line.startswith(prefixes):
                return line
        sys.exit("Error: no answer from the ESP32")


def find_uboot():
    """Return the SCSI generic node of the chip in its download mode, or None."""
    for path in Path("/sys/class/scsi_generic").glob("sg*"):
        try:
            vendor = (path / "device/vendor").read_text().strip()
            model = (path / "device/model").read_text().strip()
        except OSError:
            continue
        if vendor == "BD19" and model == "UBOOT1.00":
            return f"/dev/{path.name}"
    return None


def wait_for_uboot(timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        node = find_uboot()
        if node and os.path.exists(node):
            time.sleep(1)  # let udev set the permissions and the kernel finish its own requests
            return node
        if find_hidraw():
            return None  # the chip has started from its flash
        time.sleep(0.1)
    return None


def enter_uboot(args):
    hid = find_hidraw()
    names = [name for _, name in hid]
    start = args.start
    if start == "auto":
        start = "hid" if len(hid) == 1 and names[0].startswith("APP") else "power"
    if start == "hid" and not (len(hid) == 1 and names[0].startswith("APP")):
        sys.exit(f"Error: --start hid needs one device with its normal firmware running, found: {names or 'none'}")
    if start == "power" and hid:
        sys.exit(f"Error: {names} is still running. Disconnect the device from power and start this script again.")

    esp = Esp32(args.port)
    if start == "power":
        esp.send(f"SWAP {int(args.swap)}")
        esp.wait_for("DONE", 2)
    pause = args.pause if args.pause is not None else 1000 if start == "power" else 0
    esp.send(f"KEY {args.window} {pause}")
    line = esp.wait_for(("ARMED", "DONE"), 3)
    if line.startswith("DONE"):
        sys.exit("Error: the ESP32 could not start")
    connected = "device=connected" in line
    if start == "hid":
        if not connected:
            sys.exit("Error: the ESP32 does not see the device on D+/D-, check the wiring")
        fd = os.open(hid[0][0], os.O_RDWR)
        try:
            os.write(fd, b"\0" + ENTER_BOOTLOADER.ljust(REPORT_SIZE, b"\0"))
        finally:
            os.close(fd)
        print("Restart command sent")
    else:
        if connected:
            sys.exit("Error: the ESP32 sees a running device, disconnect it from power first")
        print(f">>> Connect the power supply of the device NOW (within {args.window} s) <<<")
    result = esp.wait_for("DONE", args.window + 3)
    connected = "CONNECTED" in result
    node = wait_for_uboot(20) if connected else None
    if node is None:
        names = [name for _, name in find_hidraw()]
        if connected and start == "power" and names:
            sys.exit(f"The device has started normally ({', '.join(names)}), the key was probably missed.\n"
                     "Disconnect it from power, start this script again and connect it after the prompt.\n"
                     "If this happens repeatedly, try --pause 3000 or --pause 300.")
        if connected:
            sys.exit(f"The chip accepted the key, but the PC could not talk to it. Atorch devices on the bus: {names or 'none'}\n"
                     "Its clock calibration has probably failed. Disconnect the device from power and try again,\n"
                     "also on another USB port (directly on the mainboard) and with --start power.")
        print(f"The download mode did not start. Atorch devices on the bus: {names or 'none'}")
        if start == "hid":
            sys.exit("Disconnect the device from power and try again with --start power.")
        sys.exit("Try again, with --swap in case D+ and D- are swapped, or use another USB port.")
    return node


def flash_size(device_id):
    """Derive the size from the capacity byte of the JEDEC id, whose byte order is not known for sure."""
    for capacity in (device_id >> 16 & 0xFF, device_id & 0xFF):
        if 0x11 <= capacity <= 0x18:  # 128 KB to 16 MB
            return 1 << capacity
    return None


def read_flash(loader, size, block, label):
    data = bytearray()
    while len(data) < size:
        data += loader.flash_read(len(data), min(block, size - len(data)))
        print(f"\r{label}: {len(data) // 1024} / {size // 1024} KB", end="", flush=True)
    print()
    return bytes(data)


def usb_session(node):
    """Return an id of the current USB connection, it changes whenever the chip connects again."""
    path = Path("/sys/class/scsi_generic", Path(node).name, "device").resolve()
    for parent in path.parents:
        if (parent / "devnum").exists():
            return f"{(parent / 'busnum').read_text().strip()}-{(parent / 'devnum').read_text().strip()}"
    return None


def start_loader(raw, node):
    """Copy the loader to the RAM and start it, unless a previous call of this script has already done that."""
    blob = LOADER.read_bytes()
    if hashlib.sha256(blob).hexdigest() != LOADER_SHA256:
        sys.exit("Error: unexpected version of bd19loader.bin")
    device = GuardedDevice(raw, len(blob))
    marker = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "jieli_flash.session")
    session = usb_session(node)
    if session and marker.is_file() and marker.read_text() == session:
        print("The loader is already running")
    else:
        rom = JL_UBOOT(device)
        for offset in range(0, len(blob), LOADER_BLOCK):
            rom.mem_write(LOADER_ADDRESS + offset, blob[offset:offset + LOADER_BLOCK])
        rom.mem_jump(LOADER_ADDRESS, LOADER_ARGUMENT)
        if session:
            marker.write_text(session)
        time.sleep(0.3)
    device.loader_running = True
    return device


def run(node, args, image):
    raw = SCSIDev(node)
    try:
        device = start_loader(raw, node)
        loader = JL_LoaderV2(device)
        block = loader.usb_buffer_size()
        key = loader.chip_key()
        online = loader.online_device()
        print(f"Chip key: 0x{key:04X}, flash type 0x{online['type']:02X}, id 0x{online['id']:06X}, buffer {block} bytes")
        size = args.size or flash_size(online["id"])
        if size is None:
            size = 0x100000
            print("Unknown flash size, reading 1 MB")
        if not 256 <= block <= 0x8000:
            block = 512
        first = read_flash(loader, size, block, "Pass 1")
        second = read_flash(loader, size, block, "Pass 2")
        if first != second:
            sys.exit("Error: the two passes differ, nothing was saved or written. Try again.")
        if first.count(first[0]) == len(first):
            print("Warning: all bytes are the same, this is not a valid dump")
        if first[:size // 2] == first[size // 2:]:
            print(f"Note: both halves are identical, the flash probably has only {size // 2048} KB")
        if device.short_reads:
            print(f"Warning: the chip reported {device.short_reads} incomplete transfers, the data may contain gaps")
        if image:
            write_firmware(device, loader, image, first, key, block, args.yes)
        else:
            path = args.read or Path(f"bd19_key{key:04X}_{size // 1024}KB_{time.strftime('%Y%m%d-%H%M%S')}.bin")
            try:
                with open(path, "xb") as f:  # never overwrites a file
                    f.write(first)
            except OSError as e:
                sys.exit(f"Error: the dump could not be saved: {e}")
            print(f"SHA-256: {hashlib.sha256(first).hexdigest()}\nSaved {path}")
    finally:
        raw.close()
    print("Disconnect the device from power to start its normal firmware.")


def write_sector(loader, address, data, block):
    """Erase, write and check one sector. Returns True if the flash contains the data afterwards."""
    for _ in range(ATTEMPTS):
        try:
            loader.flash_erase_sector(address)
            for offset in range(0, SECTOR, block):
                part = data[offset:offset + block]
                if part.strip(b"\xff"):
                    loader.flash_write(address + offset, part)
            if b"".join(loader.flash_read(address + i, block) for i in range(0, SECTOR, block)) == data:
                return True
        except SCSIException:
            time.sleep(0.3)
    return False


def write_firmware(device, loader, image, current, key, block, confirmed):
    """Replace the app area of the flash, whose current content is given."""
    if key != image.key:
        sys.exit(f"Error: the image is encrypted for the chip key 0x{image.key:04X}, nothing was written")
    start = AREA
    if not boot_header_valid(current):
        print("\nThe boot loader of the device is damaged and will be written, too. Make sure that the image is from this model.")
        start = 0
    elif current[:AREA] != image.data[:AREA]:
        sys.exit("Error: the image has another boot loader than the device, so it is probably made for another model.\n"
                 "Nothing was written.")
    if image.length > len(current):
        sys.exit("Error: the image is larger than the flash, nothing was written")
    target = image.data + current[image.length:]
    changed = [a for a in range(start, image.length, SECTOR) if current[a:a + SECTOR] != target[a:a + SECTOR]]
    if not changed:
        print("The device already contains this firmware, nothing to write")
        return
    try:
        installed = Image(current, key).model
    except ImageError as e:
        installed = f"damaged ({e})"
    print(f"\nInstalled firmware: {installed}\nNew firmware:       {image.model}")
    print(f"{len(changed)} of {(image.length - start) // SECTOR} sectors of 4 KB will be replaced. "
          f"The {'boot loader and the settings are' if start else 'settings are'} not changed.")
    print("The installed firmware is not saved, use --read before if you have no backup of it.\n"
          "Do not disconnect the device or stop the script while it is writing.")
    if not confirmed and input("Type 'write' to continue: ").strip() != "write":
        print("Cancelled, nothing was written")
        return

    # The first sector has the header of the app area. It is erased first and written last, so that an interrupted
    # update leaves no valid header and the boot loader should not start the incomplete firmware.
    others = [a for a in changed if a not in (0, AREA)]
    last = [AREA, 0] if start == 0 else [AREA]
    device.writable_sectors = frozenset([*others, *last])
    block = min(block, SECTOR)
    try:
        if not write_sector(loader, AREA, b"\xff" * SECTOR, block):
            if read_flash(loader, len(current), block, "Check") == current:
                sys.exit("Error: the flash could not be erased, it may be write protected. Nothing was changed.")
            raise OSError("the first sector could not be erased")
        for number, address in enumerate([*others, *last], 1):
            if not write_sector(loader, address, target[address:address + SECTOR], block):
                raise OSError(f"the sector at 0x{address:X} could not be written")
            print(f"\rWriting: {number} / {len(others) + len(last)} sectors", end="", flush=True)
        print()
        device.writable_sectors = frozenset()
        if read_flash(loader, len(current), block, "Check") != target:
            raise OSError("the flash content differs from the image")
    except (SCSIException, OSError, AssertionError, KeyboardInterrupt) as e:
        sys.exit(f"\nError: {e or type(e).__name__}\nThe firmware on the device is INCOMPLETE. Start the same command again. "
                 "If the device does not\nanswer any more, disconnect it from power and use --start power.")
    print("The firmware was written and checked successfully.")


def main():
    parser = argparse.ArgumentParser(description="Read or write the firmware of a JieLi AC632N chip over USB.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--read", type=Path, nargs="?", const=False, metavar="FILE",
                      help="save the flash in this new file (default: generated name in the current directory)")
    mode.add_argument("--write", type=Path, metavar="FILE", help="write the firmware from this dump or image")
    parser.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    parser.add_argument("--port", help="serial port of the ESP32-C3 (default: detect)")
    parser.add_argument("--start", choices=("auto", "hid", "power"), default="auto",
                        help="how the chip is started (default: hid if the normal firmware is running, else power)")
    parser.add_argument("--swap", action="store_true", help="D+ and D- are swapped (only for --start power)")
    parser.add_argument("--window", type=int, default=20, help="seconds to send the key (default: 20)")
    parser.add_argument("--pause", type=int,
                        help="pause after each key in us, less makes the ESP32 supply an unpowered chip through D+/D- "
                             "(default: 1000 for --start power, else 0)")
    parser.add_argument("--size", type=lambda s: int(s, 0), help="flash size in bytes (default: detect)")
    args = parser.parse_args()
    if not 1 <= args.window <= 60:
        parser.error("--window must be between 1 and 60")

    if args.pause is not None and not 0 <= args.pause <= 20000:
        parser.error("--pause must be between 0 and 20000")

    if args.read and args.read.exists():
        sys.exit(f"Error: {args.read} exists already")
    if args.read and not args.read.parent.is_dir():
        sys.exit(f"Error: the directory {args.read.parent} does not exist")
    image = None
    if args.write:
        try:
            image = Image(args.write.read_bytes())
        except (ImageError, OSError) as e:
            sys.exit(f"Error in {args.write}: {e}")
        print(f"Image: {image.describe()}")

    node = find_uboot()
    if node is None:
        node = enter_uboot(args)
    print(f"Download mode is active on {node}")
    try:
        run(node, args, image)
    except PermissionError as e:
        sys.exit(f"Error: {e}\nAccess to {node} needs root or the group 'disk'")
    except (SCSIException, OSError, AssertionError) as e:
        sys.exit(f"\nError: {e!r}\nThe flash was not changed. Disconnect the device from power and try again.")


if __name__ == "__main__":
    main()
